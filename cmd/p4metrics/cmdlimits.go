package main

import (
	"fmt"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/perforce/p4prometheus/cmd/p4metrics/config"
)

type trackingTerminator struct {
	terminator ProcessTerminator
	terminated map[int]bool
}

func (t *trackingTerminator) TerminateProcess(pid int, user, cmd string) (bool, error) {
	ok, err := t.terminator.TerminateProcess(pid, user, cmd)
	if ok {
		t.terminated[pid] = true
	}
	return ok, err
}

type cmdLimitAction struct {
	PID       int    `json:"pid"`
	User      string `json:"user"`
	Command   string `json:"command"`
	Count     int    `json:"user_cmds"`
	Threshold int    `json:"threshold"`
	Group     string `json:"group"`
}

func evaluateCmdLimits(processes []MonitorProcess, limits *config.CmdLimits, terminated map[int]bool) []cmdLimitAction {
	if limits == nil {
		return nil
	}
	users := make(map[string][]MonitorProcess)
	for _, proc := range processes {
		if (proc.State == "R" || proc.State == "I" || proc.State == "T") && !terminated[proc.Pid] {
			users[proc.User] = append(users[proc.User], proc)
		}
	}
	names := make([]string, 0, len(users))
	for user := range users {
		names = append(names, user)
	}
	sort.Strings(names)
	var actions []cmdLimitAction
	for _, user := range names {
		procs := users[user]
		var group *config.CmdLimitGroup
		for i := range limits.Groups {
			if limits.Groups[i].ReUsers != nil && limits.Groups[i].ReUsers.MatchString(user) {
				group = &limits.Groups[i]
				break
			}
		}
		if group == nil || group.UserMaxCmds == 0 || len(procs) <= group.UserMaxCmds {
			continue
		}
		sort.Slice(procs, func(i, j int) bool {
			if procs[i].TimeSeconds != procs[j].TimeSeconds {
				return procs[i].TimeSeconds > procs[j].TimeSeconds
			}
			return procs[i].Pid < procs[j].Pid
		})
		remaining := len(procs) - group.UserMaxCmds
		for _, proc := range procs {
			if proc.State == "T" {
				continue
			}
			if limits.ReCandidateCmds != nil && !limits.ReCandidateCmds.MatchString(proc.Cmd) {
				continue
			}
			actions = append(actions, cmdLimitAction{
				PID: proc.Pid, User: user, Command: proc.Cmd, Count: len(procs),
				Threshold: group.UserMaxCmds, Group: group.Description,
			})
			remaining--
			if remaining == 0 {
				break
			}
		}
	}
	return actions
}

func (p4m *P4MonitorMetrics) sendCmdLimitNotifications(kind string, actions []cmdLimitAction) {
	if len(actions) == 0 {
		return
	}
	label := "P4Metrics command limit kill candidate"
	event := "cmdlimit_kill_candidate"
	if kind == "actual" {
		label = "P4Metrics actual command limit kill"
		event = "cmdlimit_kill"
	}
	lines := []string{fmt.Sprintf("%s: %d processes.", label, len(actions))}
	for _, action := range actions {
		lines = append(lines, fmt.Sprintf("PID %d user=%s cmd=%s user_cmds=%d threshold=%d group=%s",
			action.PID, action.User, action.Command, action.Count, action.Threshold, action.Group))
	}
	key := "cmdlimit/" + kind
	p4m.sendLimitSlackNotification(key, "command limit", strings.Join(lines, "\n"))
	payload := struct {
		Event       string           `json:"event"`
		Customer    string           `json:"customer"`
		ServerID    string           `json:"serverid"`
		SDPInstance string           `json:"sdp_instance,omitempty"`
		Timestamp   string           `json:"timestamp"`
		Candidates  []cmdLimitAction `json:"candidates"`
	}{
		Event: event, Customer: p4m.vmAlertUsername, ServerID: p4m.serverID,
		SDPInstance: p4m.sdpInstance, Timestamp: time.Now().UTC().Format(time.RFC3339),
		Candidates: actions,
	}
	p4m.sendLimitVMAgentAlert(key, "command limit", payload)
}

func (p4m *P4MonitorMetrics) monitorCmdLimits(processes []MonitorProcess, terminated map[int]bool) {
	limits := p4m.config.CmdLimits
	if limits == nil || !limits.Enabled {
		return
	}
	actions := evaluateCmdLimits(processes, limits, terminated)
	p4m.metrics = append(p4m.metrics, metricStruct{
		name: "p4_cmdlimit_kill_candidates", help: "Number of command limit termination candidates in the current monitor snapshot",
		mtype: "gauge", value: strconv.Itoa(len(actions)),
	})
	if len(actions) > 0 {
		p4m.logger.Infof("Cmdlimit evaluation: %d kill candidates identified", len(actions))
		p4m.sendCmdLimitNotifications("candidate", actions)
	}
	var killed []cmdLimitAction
	for _, action := range actions {
		p4m.logger.Infof("Cmdlimit kill candidate: PID %d user=%s cmd=%s user_cmds=%d threshold=%d group=%s",
			action.PID, action.User, action.Command, action.Count, action.Threshold, action.Group)
		if !limits.EnforceKills {
			continue
		}
		ok, err := p4m.terminator.TerminateProcess(action.PID, action.User, action.Command)
		if !ok {
			p4m.logger.Warnf("Cmdlimit failed to terminate PID %d (%s from %s): %v", action.PID, action.Command, action.User, err)
			continue
		}
		p4m.cmdlimitKillCount++
		killed = append(killed, action)
	}
	p4m.sendCmdLimitNotifications("actual", killed)
	p4m.metrics = append(p4m.metrics, metricStruct{
		name: "p4_cmdlimit_kills_total", help: "Total successful command limit termination requests",
		mtype: "counter", value: strconv.Itoa(p4m.cmdlimitKillCount),
	})
}
