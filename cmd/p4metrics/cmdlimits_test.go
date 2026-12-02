package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"runtime"
	"testing"

	"github.com/perforce/p4prometheus/cmd/p4metrics/config"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestEvaluateCmdLimits(t *testing.T) {
	limits := &config.CmdLimits{
		ReCandidateCmds: regexp.MustCompile("^(sync|IDLE)$"),
		Groups: []config.CmdLimitGroup{
			{ReUsers: regexp.MustCompile("^svc_"), UserMaxCmds: 0},
			{ReUsers: regexp.MustCompile(".*"), UserMaxCmds: 2},
		},
	}
	processes := []MonitorProcess{
		{Pid: 1, User: "alice", State: "R", Cmd: "edit", TimeSeconds: 100},
		{Pid: 2, User: "alice", State: "I", Cmd: "IDLE", TimeSeconds: 60},
		{Pid: 3, User: "alice", State: "R", Cmd: "sync", TimeSeconds: 30},
		{Pid: 4, User: "alice", State: "R", Cmd: "sync", TimeSeconds: 30},
		{Pid: 5, User: "alice", State: "B", Cmd: "sync", TimeSeconds: 200},
		{Pid: 6, User: "svc_test", State: "R", Cmd: "sync"},
		{Pid: 7, User: "svc_test", State: "R", Cmd: "sync"},
		{Pid: 8, User: "svc_test", State: "R", Cmd: "sync"},
	}
	actions := evaluateCmdLimits(processes, limits, nil)
	require.Len(t, actions, 2)
	assert.Equal(t, []int{2, 3}, []int{actions[0].PID, actions[1].PID})
	assert.Equal(t, 4, actions[0].Count)
	actions = evaluateCmdLimits(processes, limits, map[int]bool{2: true})
	require.Len(t, actions, 1)
	assert.Equal(t, 3, actions[0].PID)
	assert.Empty(t, evaluateCmdLimits(processes, limits, map[int]bool{2: true, 3: true}))
	limits.ReCandidateCmds = regexp.MustCompile("^IDLE$")
	assert.Len(t, evaluateCmdLimits(processes, limits, nil), 1)
}

func TestEvaluateCmdLimitsTerminatingProcesses(t *testing.T) {
	limits := &config.CmdLimits{
		Groups: []config.CmdLimitGroup{{ReUsers: regexp.MustCompile(".*"), UserMaxCmds: 2}},
	}
	processes := []MonitorProcess{
		{Pid: 1, User: "alice", State: "T", Cmd: "sync", TimeSeconds: 100},
		{Pid: 2, User: "alice", State: "R", Cmd: "sync", TimeSeconds: 50},
		{Pid: 3, User: "alice", State: "I", Cmd: "IDLE", TimeSeconds: 10},
	}
	actions := evaluateCmdLimits(processes, limits, nil)
	require.Len(t, actions, 1)
	assert.Equal(t, 2, actions[0].PID, "already terminating processes are not selected")
	assert.Equal(t, 3, actions[0].Count)

	assert.Empty(t, evaluateCmdLimits(processes, limits, map[int]bool{1: true}),
		"a successful termination earlier in this update is excluded")
	assert.Empty(t, evaluateCmdLimits(processes, limits, map[int]bool{2: true}),
		"a running process terminated earlier in this update is excluded")
	actions = evaluateCmdLimits(processes, limits, nil)
	require.Len(t, actions, 1, "terminating entries count again on the next update")
	assert.Equal(t, 2, actions[0].PID)

	limits.Groups[0].UserMaxCmds = 1
	assert.Empty(t, evaluateCmdLimits([]MonitorProcess{
		{Pid: 1, User: "alice", State: "T"},
		{Pid: 4, User: "alice", State: "T"},
	}, limits, nil), "do not reterminate already terminating entries")
}

func TestCmdLimitsEnforcementAndNotifications(t *testing.T) {
	var alerts []map[string]interface{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload map[string]interface{}
		require.NoError(t, json.NewDecoder(r.Body).Decode(&payload))
		alerts = append(alerts, payload)
		w.WriteHeader(http.StatusOK)
	}))
	defer server.Close()
	cfg := config.Config{
		CmdLimits: &config.CmdLimits{Enabled: true, Groups: []config.CmdLimitGroup{
			{ReUsers: regexp.MustCompile(".*"), UserMaxCmds: 1},
		}},
		Notifications: config.NotificationConfig{CooldownSeconds: 300, Slack: config.SlackConfig{Enabled: true, WebhookURL: server.URL}},
	}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.vmAlertURL, p4m.vmAlertUsername, p4m.vmAlertPassword = server.URL, "customer", "secret"
	terminator := &FakeTerminator{}
	p4m.terminator = terminator
	processes := []MonitorProcess{
		{Pid: 1, User: "alice", Cmd: "sync", State: "R", TimeSeconds: 20},
		{Pid: 2, User: "alice", Cmd: "sync", State: "R", TimeSeconds: 10},
	}
	p4m.monitorCmdLimits(processes, nil)
	assert.Empty(t, terminator.TerminatedPIDs)
	require.Len(t, alerts, 2)
	assert.Contains(t, alerts[0]["text"], "command limit kill candidate")
	assert.Equal(t, "cmdlimit_kill_candidate", alerts[1]["event"])
	assert.Equal(t, "1", p4m.metrics[0].value)

	cfg.CmdLimits.EnforceKills = true
	p4m.monitorCmdLimits(processes, nil)
	assert.Equal(t, []int{1}, terminator.TerminatedPIDs)
	require.Len(t, alerts, 4)
	assert.Contains(t, alerts[2]["text"], "actual command limit kill")
	assert.Equal(t, "cmdlimit_kill", alerts[3]["event"])
	assert.Equal(t, 1, p4m.cmdlimitKillCount)
	p4m.sendOOMSlackNotification("candidate", []KillAction{{Pid: 9}})
	p4m.sendOOMVMAgentAlert("candidate", []KillAction{{Pid: 9}})
	assert.Len(t, alerts, 6, "memory and command alerts have independent cooldowns")
}

func TestMonitorProcessesCmdAndMemoryLimits(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("memory limits require Linux")
	}
	cfg := config.Config{
		MetricsRoot: t.TempDir(),
		MemLimits: &config.MemLimits{Enabled: true, EnforceKills: true, Groups: []config.MemLimitGroup{
			{ReUsers: regexp.MustCompile(".*"), CmdMaxValueInt: 100},
		}},
		CmdLimits: &config.CmdLimits{Enabled: true, EnforceKills: true, Groups: []config.CmdLimitGroup{
			{ReUsers: regexp.MustCompile(".*"), UserMaxCmds: 1},
		}},
	}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.p4Cmd = fmt.Sprintf("%q -test.run=^TestMonitorCommandHelper$ --", os.Args[0])
	p4m.memReader = &FakeMemReader{TotalMemory: 1000, RSSByPid: map[int]int64{1: 200, 2: 50}}
	terminator := &FakeTerminator{}
	p4m.terminator = terminator
	p4m.monitorProcesses()
	assert.Equal(t, []int{1}, terminator.TerminatedPIDs)
	assert.Contains(t, p4m.getCumulativeMetrics(), "p4_cmdlimit_kill_candidates{} 0")
}

func TestMonitorProcessesCmdLimits(t *testing.T) {
	cfg := config.Config{
		MetricsRoot: t.TempDir(),
		CmdLimits: &config.CmdLimits{Enabled: true, Groups: []config.CmdLimitGroup{
			{ReUsers: regexp.MustCompile(".*"), UserMaxCmds: 1},
		}},
	}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.p4Cmd = fmt.Sprintf("%q -test.run=^TestMonitorCommandHelper$ --", os.Args[0])
	p4m.dryrun = true
	p4m.monitorProcesses()
	output := p4m.getCumulativeMetrics()
	assert.Contains(t, output, "p4_cmdlimit_kill_candidates{} 1")
	assert.Contains(t, output, "p4_cmdlimit_kills_total{} 0")
}

func TestCmdLimitsFailedTermination(t *testing.T) {
	cfg := config.Config{CmdLimits: &config.CmdLimits{
		Enabled: true, EnforceKills: true,
		Groups: []config.CmdLimitGroup{{ReUsers: regexp.MustCompile(".*"), UserMaxCmds: 1}},
	}}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.terminator = &FakeTerminator{ShouldFail: true}
	p4m.monitorCmdLimits([]MonitorProcess{
		{Pid: 1, User: "alice", State: "R"},
		{Pid: 2, User: "alice", State: "R"},
	}, nil)
	assert.Equal(t, 0, p4m.cmdlimitKillCount)
	assert.Equal(t, "0", p4m.metrics[1].value)
}

func TestCmdLimitsMetricsAndTerminationOrder(t *testing.T) {
	cfg := config.Config{CmdLimits: &config.CmdLimits{
		Enabled: true, EnforceKills: true,
		Groups: []config.CmdLimitGroup{{ReUsers: regexp.MustCompile(".*"), UserMaxCmds: 1}},
	}}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	terminator := &FakeTerminator{}
	p4m.terminator = terminator
	processes := []MonitorProcess{
		{Pid: 4, User: "alice", State: "R", TimeSeconds: 30},
		{Pid: 2, User: "alice", State: "R", TimeSeconds: 100},
		{Pid: 3, User: "alice", State: "I", TimeSeconds: 30},
		{Pid: 1, User: "alice", State: "R", TimeSeconds: 10},
	}
	p4m.startMonitor("monitorProcesses", "p4_monitor")
	p4m.monitorCmdLimits(processes, nil)
	assert.Equal(t, []int{2, 3, 4}, terminator.TerminatedPIDs)
	output := p4m.getCumulativeMetrics()
	assert.Contains(t, output, "# TYPE p4_cmdlimit_kill_candidates gauge")
	assert.Contains(t, output, "p4_cmdlimit_kill_candidates{} 3")
	assert.Contains(t, output, "# TYPE p4_cmdlimit_kills_total counter")
	assert.Contains(t, output, "p4_cmdlimit_kills_total{} 3")

	p4m.startMonitor("monitorProcesses", "p4_monitor")
	p4m.monitorCmdLimits(processes[:1], nil)
	output = p4m.getCumulativeMetrics()
	assert.Contains(t, output, "p4_cmdlimit_kill_candidates{} 0")
	assert.Contains(t, output, "p4_cmdlimit_kills_total{} 3")
}

func TestTrackingTerminator(t *testing.T) {
	recorded := make(map[int]bool)
	fake := &FakeTerminator{ShouldFail: true}
	tracker := &trackingTerminator{fake, recorded}
	ok, err := tracker.TerminateProcess(1, "alice", "sync")
	assert.False(t, ok)
	assert.Error(t, err)
	assert.Empty(t, recorded)
	fake.ShouldFail = false
	ok, err = tracker.TerminateProcess(2, "alice", "sync")
	assert.True(t, ok)
	assert.NoError(t, err)
	assert.Equal(t, map[int]bool{2: true}, recorded)
}

func TestCmdLimitsNotificationRetriesAfterFailure(t *testing.T) {
	requests := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests++
		if requests == 1 {
			w.WriteHeader(http.StatusServiceUnavailable)
		}
	}))
	defer server.Close()
	cfg := config.Config{Notifications: config.NotificationConfig{
		CooldownSeconds: 300, Slack: config.SlackConfig{Enabled: true, WebhookURL: server.URL},
	}}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	actions := []cmdLimitAction{{PID: 1, User: "alice"}}
	p4m.sendCmdLimitNotifications("candidate", actions)
	p4m.sendCmdLimitNotifications("candidate", actions)
	p4m.sendCmdLimitNotifications("candidate", actions)
	assert.Equal(t, 2, requests)
}
