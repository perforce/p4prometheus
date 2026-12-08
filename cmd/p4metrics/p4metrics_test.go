// Test packa for p4metrics
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path"
	"reflect"
	"regexp"
	"runtime"
	"sort"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/perforce/p4prometheus/cmd/p4metrics/config"
	"github.com/sirupsen/logrus"
	"github.com/stretchr/testify/assert"
)

// If you want to debug a particular test (and output debug info):
//
//	go test -run TestRemovedFromMonitorTable -args -debug
var testDebug = flag.Bool("debug", false, "Set for debug")

var (
	tlogger = &logrus.Logger{Out: os.Stderr,
		Formatter: &logrus.TextFormatter{TimestampFormat: "15:04:05.000", FullTimestamp: true},
		// Level:     logrus.DebugLevel}
		Level: logrus.InfoLevel}
)

func initLogger() {
	logrus.SetFormatter(&logrus.TextFormatter{TimestampFormat: "15:04:05.000", FullTimestamp: true})
	tlogger.SetReportCaller(true)
	if *testDebug {
		tlogger.Level = logrus.DebugLevel
	}
}

type metricValue struct {
	key        string
	name       string
	value      string
	labelName  string
	labelValue string
}
type metricValues []metricValue

func compareMetricValues(t *testing.T, expected metricValues, actual []metricStruct) {
	t.Helper()

	expMap := make(map[string]metricValue)
	for _, exp := range expected {
		k := exp.name
		exp.key = k
		if exp.labelName != "" {
			k = fmt.Sprintf("%s/%s/%s", k, exp.labelName, exp.labelValue)
			exp.key = k
		}
		expMap[k] = exp
	}
	actualMap := make(map[string]metricValue)
	for _, metric := range actual {
		k := metric.name
		if len(metric.labels) > 0 {
			if metric.labels[0].name != "" {
				k = fmt.Sprintf("%s/%s/%s", k, metric.labels[0].name, metric.labels[0].value)
			}
			actualMap[k] = metricValue{key: k, name: metric.name, value: metric.value,
				labelName: metric.labels[0].name, labelValue: metric.labels[0].value}
		} else {
			actualMap[k] = metricValue{key: k, name: metric.name, value: metric.value}
		}
	}
	if len(actual) != len(expected) {
		t.Errorf("metric count mismatch: got %d metrics, want %d",
			len(actual), len(expected))
	}
	for _, exp := range expMap {
		actualMetric, exists := actualMap[exp.key]
		if !exists {
			t.Errorf("missing metric %q", exp.key)
			continue
		}
		if actualMetric.value != exp.value {
			t.Errorf("metric %q: got value %q, want %q",
				exp.key, actualMetric.value, exp.value)
		}
	}
	for _, am := range actualMap {
		found := false
		for _, exp := range expMap {
			if am.key == exp.key {
				found = true
				if exp.value != am.value {
					t.Errorf("metric %q: got value %q, want %q",
						exp.key, am.value, exp.value)
				}
				break
			}
		}
		if !found {
			t.Errorf("unexpected metric %q", am.key)
		}
	}
}

func TestParseSyncReplicaLog(t *testing.T) {
	cfg := config.Config{SDPInstance: "1"}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	lines := []string{
		"2026-08-28 08:00:01 /p4/common/bin/sync_replica.sh: Starting sync_replica.sh",
		"2026-08-28 08:22:35 /p4/common/bin/sync_replica.sh: ERROR!!! - pubg-p4-commit-rep p4_1 /p4/common/bin/sync_replica.sh: Offline journal replay failed. Abort!",
		"2026-09-10 09:01:36 /p4/common/bin/sync_replica.sh: End p4_1 sync replica",
	}

	start, end, hasError, err := p4m.parseSyncReplicaLog(lines)
	assert.NoError(t, err)
	assert.True(t, hasError)
	assert.Equal(t, time.Date(2026, 8, 28, 8, 0, 1, 0, time.UTC), start)
	assert.Equal(t, time.Date(2026, 9, 10, 9, 1, 36, 0, time.UTC), end)
}

func TestVerifyHostDisabled(t *testing.T) {
	tests := []struct {
		name     string
		lines    []string
		disabled bool
	}{
		{
			name: "explicit false",
			lines: []string{
				"Verify-Host:",
				"\tfalse",
			},
			disabled: true,
		},
		{
			name: "explicit true",
			lines: []string{
				"Verify-Host:",
				"\ttrue",
			},
		},
		{
			name: "default value",
			lines: []string{
				"Verify-Host:",
				"\t... use default value",
			},
		},
		{
			name: "not configured",
			lines: []string{
				"Service-URL:",
				"\thttps://ppn.perforce.com:3000",
			},
		},
	}

	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			assert.Equal(t, test.disabled, verifyHostDisabled(test.lines))
		})
	}
}

func TestGetCertificateExpiryTLSVerification(t *testing.T) {
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	defer server.Close()

	cfg := config.Config{}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	_, err := p4m.getCertificateExpiry(server.URL, false)
	assert.Error(t, err)

	expiry, err := p4m.getCertificateExpiry(server.URL, true)
	assert.NoError(t, err)
	assert.Equal(t, server.Certificate().NotAfter, expiry)
}

func TestAuthCommandHelper(t *testing.T) {
	index := -1
	for i, arg := range os.Args {
		if arg == "--" {
			index = i
			break
		}
	}
	if index == -1 {
		return
	}
	args := os.Args[index+1:]
	if len(args) < 5 {
		os.Exit(2)
	}
	marker, serviceURL, verifyHost, extension := args[0], args[1], args[2], args[3]
	f, err := os.OpenFile(marker, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0600)
	if err != nil {
		os.Exit(2)
	}
	if _, err := f.WriteString("p4\n"); err != nil {
		os.Exit(2)
	}
	if err := f.Close(); err != nil {
		os.Exit(2)
	}
	switch strings.Join(args[4:], " ") {
	case "extension --list --type extensions":
		if extension == "present" {
			fmt.Println("extension Auth::loginhook")
		}
	case "extension --configure Auth::loginhook -o":
		fmt.Printf("Service-URL:\n\t%s\nVerify-Host:\n\t%s\n", serviceURL, verifyHost)
	default:
		os.Exit(2)
	}
	os.Exit(0)
}

func TestMonitorHelixAuthSvcConfiguration(t *testing.T) {
	var requests atomic.Int32
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		if r.Method == http.MethodGet && r.URL.Path == "/status" {
			fmt.Fprint(w, `{"app_version":"1.2.3","status":"ok"}`)
		}
	}))
	defer server.Close()

	for _, test := range []struct {
		name, verifyHost, extension  string
		monitor, secure, wantMetrics bool
		wantP4, wantRequests         int
	}{
		{"disabled", "true", "present", false, true, false, 0, 0},
		{"extension absent", "true", "absent", true, true, false, 1, 0},
		{"secure self-signed", "true", "present", true, true, false, 2, 0},
		{"config skips verification", "true", "present", true, false, true, 2, 2},
		{"extension skips verification", "false", "present", true, true, true, 2, 2},
	} {
		t.Run(test.name, func(t *testing.T) {
			requests.Store(0)
			dir := t.TempDir()
			marker := path.Join(dir, "p4-calls")
			cfg := config.Config{MetricsRoot: dir, MonitorP4Auth: test.monitor, P4AuthSecure: test.secure}
			env := map[string]string{}
			logger := logrus.New()
			logger.SetOutput(io.Discard)
			p4m := newP4MonitorMetrics(&cfg, &env, logger)
			p4m.serverID = "test"
			p4m.p4Cmd = fmt.Sprintf("%q -test.run=^TestAuthCommandHelper$ -- %q %q %q %q",
				os.Args[0], marker, server.URL, test.verifyHost, test.extension)
			metricsFile := p4m.metricsFilename("p4_auth_ssl_info")
			if err := os.WriteFile(metricsFile, []byte("stale"), 0600); err != nil {
				t.Fatal(err)
			}

			p4m.monitorHelixAuthSvc()

			if test.wantP4 == 0 {
				assert.NoFileExists(t, marker)
			} else {
				calls, err := os.ReadFile(marker)
				if assert.NoError(t, err) {
					assert.Equal(t, test.wantP4, strings.Count(string(calls), "p4\n"))
				}
			}
			assert.Equal(t, int32(test.wantRequests), requests.Load())
			if test.wantMetrics {
				output, err := os.ReadFile(metricsFile)
				if assert.NoError(t, err) {
					assert.Contains(t, string(output), "p4_auth_ssl_cert_expires")
					assert.Contains(t, string(output), `p4_auth_version{serverid="test",version="1.2.3"} 1`)
				}
			} else {
				assert.NoFileExists(t, metricsFile)
			}
		})
	}
}

func TestOOMSlackMessageFormatting(t *testing.T) {
	cfg := config.Config{
		Notifications: config.NotificationConfig{
			Slack: config.SlackConfig{Enabled: true, WebhookURL: "https://example.com/slack"},
		},
	}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	acts := []KillAction{
		{Pid: 1111, User: "alice", Cmd: "sync", RSSBytes: 2 * 1024 * 1024 * 1024, MemPercentage: 51.2, ReasonType: "cmd_max_percentage", ThresholdValue: "50%"},
		{Pid: 2222, User: "bob", Cmd: "print", RSSBytes: 1 * 1024 * 1024 * 1024, MemPercentage: 31.7, ReasonType: "user_cumulative_max_percentage", ThresholdValue: "30%"},
	}
	msg := p4m.buildOOMSlackMessage("candidate", acts)
	assert.Contains(t, msg, "OOM kill candidate")
	assert.Contains(t, msg, "alice")
	assert.Contains(t, msg, "sync")
	assert.Contains(t, msg, "2 candidates")
	t.Logf("OOM candidate Slack message:\n%s", msg)
	t.Logf("OOM actual-kill Slack message:\n%s", p4m.buildOOMSlackMessage("actual", acts))
}

func TestSendOOMVMAgentAlert(t *testing.T) {
	var receivedAlert map[string]interface{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		assert.Equal(t, http.MethodPost, r.Method)
		assert.Equal(t, "/alerts/", r.URL.Path)
		username, password, ok := r.BasicAuth()
		assert.True(t, ok)
		assert.Equal(t, "customer", username)
		assert.Equal(t, "secret", password)
		assert.NoError(t, json.NewDecoder(r.Body).Decode(&receivedAlert))
		w.WriteHeader(http.StatusOK)
	}))
	defer server.Close()

	cfg := config.Config{SDPInstance: "1"}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.vmAlertURL = server.URL + "/alerts/"
	p4m.vmAlertUsername = "customer"
	p4m.vmAlertPassword = "secret"
	p4m.serverID = "edge-1"
	counts := &oomUserCommandCounts{Total: 7, ByState: map[string]int{"R": 2, "I": 3, "B": 1, "T": 1}, Idle: 3}
	p4m.sendOOMVMAgentAlert("candidate", []KillAction{{
		Pid: 1111, User: "alice", Cmd: "sync", RSSBytes: 2 * 1024 * 1024 * 1024,
		MemPercentage: 51.2, ReasonType: "cmd_max_percentage", ThresholdValue: "50%",
	}, {
		Pid: 2222, User: "bob", Cmd: "IDLE", RSSBytes: 100,
		ReasonType: "user_cumulative_max_percentage", ThresholdValue: "60%", UserCommands: counts,
	}, {
		Pid: 3333, User: "bob", Cmd: "IDLE", RSSBytes: 200,
		ReasonType: "user_cumulative_max_percentage", ThresholdValue: "60%", UserCommands: counts,
	}})

	assert.Equal(t, "oom_kill_candidate", receivedAlert["event"])
	assert.Equal(t, "customer", receivedAlert["customer"])
	assert.Equal(t, "edge-1", receivedAlert["serverid"])
	if assert.Len(t, receivedAlert["candidates"], 3) {
		candidate := receivedAlert["candidates"].([]interface{})[0].(map[string]interface{})
		assert.Equal(t, float64(1111), candidate["pid"])
		assert.Equal(t, "alice", candidate["user"])
		assert.Equal(t, "sync", candidate["command"])
	}
	if assert.Len(t, receivedAlert["candidate_groups"], 1) {
		group := receivedAlert["candidate_groups"].([]interface{})[0].(map[string]interface{})
		assert.Equal(t, "bob", group["user"])
		assert.Equal(t, []interface{}{float64(2222), float64(3333)}, group["pids"])
		assert.Equal(t, float64(2), group["process_count"])
		assert.Equal(t, float64(300), group["rss_bytes"])
		assert.Equal(t, "60%", group["threshold"])
		userCommands := group["user_commands"].(map[string]interface{})
		assert.Equal(t, float64(7), userCommands["total"])
		assert.Equal(t, float64(3), userCommands["idle"])
		assert.Equal(t, map[string]interface{}{"R": float64(2), "I": float64(3), "B": float64(1), "T": float64(1)}, userCommands["by_state"])
	}
}

func TestOOMCumulativeSlackSummary(t *testing.T) {
	cfg := config.Config{}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	counts := &oomUserCommandCounts{Total: 7, ByState: map[string]int{"T": 1, "R": 2, "I": 3, "B": 1}, Idle: 3}
	actions := []KillAction{
		{Pid: 11, User: "alice", Cmd: "IDLE", RSSBytes: 1024, ReasonType: "user_cumulative_max_percentage", ThresholdValue: "60%", UserCommands: counts},
		{Pid: 22, User: "bob", Cmd: "sync", RSSBytes: 4096, ReasonType: "cmd_max_value", ThresholdValue: "2KiB"},
		{Pid: 33, User: "alice", Cmd: "sync", RSSBytes: 2048, ReasonType: "user_cumulative_max_percentage", ThresholdValue: "60%", UserCommands: counts},
		{Pid: 44, User: "carol", Cmd: "IDLE", RSSBytes: 1024, ReasonType: "user_cumulative_max_percentage", ThresholdValue: "70%"},
		{Pid: 55, User: "alice", Cmd: "IDLE", RSSBytes: 1024, ReasonType: "user_cumulative_max_value", ThresholdValue: "2KiB", UserCommands: counts},
	}
	for _, kind := range []string{"candidate", "actual"} {
		t.Run(kind, func(t *testing.T) {
			msg := p4m.buildOOMSlackMessage(kind, actions)
			assert.Contains(t, msg, "5 candidates detected.")
			assert.Contains(t, msg, "user=alice processes=2 PIDs=11,33 candidate_rss=3.00 KB threshold=60% reason=user_cumulative_max_percentage; user_commands=7 states=(B=1, I=3, R=2, T=1) IDLE=3")
			assert.Contains(t, msg, "PID 22 user=bob cmd=sync")
			assert.Contains(t, msg, "user=carol processes=1 PIDs=44")
			assert.Contains(t, msg, "user=alice processes=1 PIDs=55 candidate_rss=1.00 KB threshold=2KiB reason=user_cumulative_max_value")
			assert.Equal(t, 5, len(strings.Split(msg, "\n")), "one header, one individual, and three grouped lines")
		})
	}
}

func TestOOMCandidateUserCommandCounts(t *testing.T) {
	processes := []MonitorProcess{
		{Pid: 1, State: "I", User: "alice", Cmd: "IDLE", TimeSeconds: 50},
		{Pid: 2, State: "I", User: "alice", Cmd: "IDLE", TimeSeconds: 40},
		{Pid: 3, State: "R", User: "alice", Cmd: "sync", TimeSeconds: 30},
		{Pid: 4, State: "R", User: "alice", Cmd: "edit", TimeSeconds: 20},
		{Pid: 5, State: "B", User: "alice", Cmd: "sync"},
		{Pid: 6, State: "T", User: "alice", Cmd: "sync"},
		{Pid: 7, State: "R", User: "bob", Cmd: "sync"},
	}
	limits := &config.MemLimits{
		Enabled: true, ReCandidateCmds: regexp.MustCompile("^(IDLE|sync)$"),
		Groups: []config.MemLimitGroup{{ReUsers: regexp.MustCompile(".*"), UserCumulativeMaxPercentageInt: 20}},
	}
	reader := &FakeMemReader{TotalMemory: 1000, RSSByPid: map[int]int64{1: 100, 2: 100, 3: 100, 4: 100, 6: 50, 7: 100}}
	eval, err := evaluateMemLimits(processes, limits, reader, tlogger)
	assert.NoError(t, err)
	if !assert.Len(t, eval.KillCandidates, 2) {
		return
	}
	for _, action := range eval.KillCandidates {
		assert.Equal(t, "alice", action.User)
		assert.Equal(t, &oomUserCommandCounts{
			Total: 6, ByState: map[string]int{"I": 2, "R": 2, "B": 1, "T": 1}, Idle: 2,
		}, action.UserCommands, "counts include non-candidates, excluded states and failed RSS reads, but not other users")
	}
}

func TestVMAgentAlertURLUsesDataPushGatewayPort(t *testing.T) {
	assert.Equal(t,
		"https://monitor.example.com:9092/alerts/",
		strings.Replace("https://monitor.example.com:9093", ":9093", ":9092", 1)+"/alerts/")
}

func TestOOMNotificationCooldown(t *testing.T) {
	for _, route := range []string{"slack", "vmagent"} {
		t.Run(route, func(t *testing.T) {
			var requests int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				atomic.AddInt32(&requests, 1)
				w.WriteHeader(http.StatusOK)
			}))
			defer server.Close()
			cfg := config.Config{Notifications: config.NotificationConfig{
				CooldownSeconds: 900,
				Slack:           config.SlackConfig{Enabled: true, WebhookURL: server.URL},
			}}
			env := map[string]string{}
			p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
			p4m.vmAlertURL, p4m.vmAlertUsername, p4m.vmAlertPassword = server.URL, "customer", "secret"
			send := p4m.sendOOMSlackNotification
			otherRoute := p4m.sendOOMVMAgentAlert
			if route == "vmagent" {
				send, otherRoute = otherRoute, send
			}
			actions := []KillAction{{Pid: 1111, User: "alice", MemPercentage: 61}}
			send("candidate", nil)
			assert.Equal(t, int32(0), atomic.LoadInt32(&requests))
			send("candidate", actions)
			assert.Equal(t, int32(1), atomic.LoadInt32(&requests))
			last := p4m.oomNotificationTimes[route+"/candidate"]
			assert.True(t, p4m.oomNotificationCoolingDown(route, "candidate", last.Add(900*time.Second-time.Nanosecond)))
			assert.False(t, p4m.oomNotificationCoolingDown(route, "candidate", last.Add(900*time.Second)))
			actions[0] = KillAction{Pid: 2222, User: "bob", MemPercentage: 75}
			send("candidate", actions)
			assert.Equal(t, int32(1), atomic.LoadInt32(&requests), "changed candidates must not bypass cooldown")
			send("actual", actions)
			send("actual", actions)
			assert.Equal(t, int32(2), atomic.LoadInt32(&requests), "actual kills have their own cooldown")
			otherRoute("candidate", actions)
			assert.Equal(t, int32(3), atomic.LoadInt32(&requests), "routes have independent cooldowns")

			// A custom 15-minute cooldown must still suppress after five minutes.
			p4m.oomNotificationTimes[route+"/candidate"] = time.Now().Add(-6 * time.Minute)
			send("candidate", actions)
			assert.Equal(t, int32(3), atomic.LoadInt32(&requests))
			p4m.oomNotificationTimes[route+"/candidate"] = time.Now().Add(-15 * time.Minute)
			send("candidate", actions)
			assert.Equal(t, int32(4), atomic.LoadInt32(&requests), "send again after cooldown")

			cfg.Notifications.CooldownSeconds = 0
			send("candidate", actions)
			send("candidate", actions)
			assert.Equal(t, int32(6), atomic.LoadInt32(&requests), "zero disables cooldown")
		})
	}
}

func TestOOMNotificationFailureDoesNotStartCooldown(t *testing.T) {
	for _, route := range []string{"slack", "vmagent"} {
		t.Run(route, func(t *testing.T) {
			var requests int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if atomic.AddInt32(&requests, 1) == 1 {
					w.WriteHeader(http.StatusServiceUnavailable)
					return
				}
				w.WriteHeader(http.StatusOK)
			}))
			defer server.Close()
			cfg := config.Config{Notifications: config.NotificationConfig{
				CooldownSeconds: 300,
				Slack:           config.SlackConfig{Enabled: true, WebhookURL: server.URL},
			}}
			env := map[string]string{}
			p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
			p4m.vmAlertURL, p4m.vmAlertUsername, p4m.vmAlertPassword = server.URL, "customer", "secret"
			send := p4m.sendOOMSlackNotification
			if route == "vmagent" {
				send = p4m.sendOOMVMAgentAlert
			}
			actions := []KillAction{{Pid: 1111}}
			send("candidate", actions)
			send("candidate", actions)
			send("candidate", actions)
			assert.Equal(t, int32(2), atomic.LoadInt32(&requests), "retry after failure, suppress after success")
		})
	}
}

type oomSlackTestTransport func(*http.Request) (*http.Response, error)

func (f oomSlackTestTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	return f(req)
}

func TestOOMSlackBotCooldownRequiresSuccessfulAPIResponse(t *testing.T) {
	transport := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = transport })
	requests := 0
	responses := []string{`{"ok":false,"error":"ratelimited"}`, `invalid JSON`, `{"ok":true}`}
	http.DefaultTransport = oomSlackTestTransport(func(req *http.Request) (*http.Response, error) {
		assert.Equal(t, "https://slack.com/api/chat.postMessage", req.URL.String())
		body := responses[requests]
		requests++
		return &http.Response{
			StatusCode: http.StatusOK,
			Body:       io.NopCloser(strings.NewReader(body)),
			Header:     make(http.Header),
		}, nil
	})
	cfg := config.Config{Notifications: config.NotificationConfig{
		CooldownSeconds: 300,
		Slack:           config.SlackConfig{Enabled: true, Mode: "bot", BotToken: "test-token", ChannelID: "test-channel"},
	}}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	for i := 0; i < 4; i++ {
		p4m.sendOOMSlackNotification("candidate", []KillAction{{Pid: 1111}})
	}
	assert.Equal(t, 3, requests, "API errors must not start a cooldown; success must")
}

func TestP4MetricsLicense(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.p4license = map[string]string{
		"userCount":            "893",
		"userLimit":            "1000",
		"licenseExpires":       "1677628800",
		"licenseTimeRemaining": "34431485",
		"supportExpires":       "1677628800"}
	p4m.parseLicense()
	assert.Equal(t, 5, len(p4m.metrics))
	tlogger.Debugf("Metrics: %q", p4m.metrics)

	p4m.metrics = make([]metricStruct, 0)
	p4m.p4license = map[string]string{
		"userCount":      "893",
		"userLimit":      "1000",
		"supportExpires": "1772323200"}
	p4m.p4info["Server license"] = "Perforce Software, Inc. 999 users (support ends 2025/02/28)"
	p4m.p4info["Server date"] = "2025/01/28 03:29:58 -0800 PST"
	p4m.parseLicense()
	expected := metricValues{
		{name: "p4_licensed_user_count", value: "893"},
		{name: "p4_licensed_user_limit", value: "1000"},
		{name: "p4_license_time_remaining", value: "34259402"},
		{name: "p4_license_support_expires", value: "1772323200"},
		{name: "p4_license_info", value: "1", labelName: "licenseInfo", labelValue: "Perforce Software, Inc. 999 users"},
	}
	assert.Equal(t, len(expected), len(p4m.metrics))
	tlogger.Debugf("Metrics: %q", p4m.metrics)
	compareMetricValues(t, expected, p4m.metrics)

	p4m.metrics = make([]metricStruct, 0)
	p4m.p4license = map[string]string{
		"isLicensed":      "no",
		"userCount":       "1",
		"userLimit":       "unlimited",
		"userSoftLimit":   "5",
		"clientCount":     "0",
		"clientLimit":     "unlimited",
		"clientSoftLimit": "20",
		"fileCount":       "0",
		"fileLimit":       "unlimited",
		"fileSoftLimit":   "1000",
		"repoCount":       "0",
		"repoLimit":       "3",
		"repoSoftLimit":   "3"}
	p4m.p4info["Server license"] = "none"
	p4m.p4info["Server date"] = "2025/01/28 03:29:58 -0800 PST"
	p4m.parseLicense()
	expected = metricValues{
		{name: "p4_licensed_user_count", value: "1"},
		// {name: "p4_licensed_user_limit", value: "unlimited"},
		{name: "p4_license_info", value: "1", labelName: "licenseInfo", labelValue: "none"},
	}
	assert.Equal(t, len(expected), len(p4m.metrics))
	tlogger.Debugf("Metrics: %q", p4m.metrics)
	compareMetricValues(t, expected, p4m.metrics)

	p4m.metrics = make([]metricStruct, 0)
	p4m.p4license = map[string]string{
		"isLicensed":     "yes",
		"userCount":      "84",
		"userLimit":      "472",
		"clientCount":    "-",
		"clientLimit":    "unlimited",
		"fileCount":      "-",
		"fileLimit":      "unlimited",
		"repoCount":      "-",
		"repoLimit":      "unlimited",
		"supportExpires": "1764892800", // --- THIS IS December 5, 2025 (GMT)
	}
	p4m.p4info["Server license"] = "none"
	p4m.p4info["Server date"] = "2025/04/28 03:29:58 -0800 PST"
	p4m.parseLicense()
	expected = metricValues{
		{name: "p4_licensed_user_count", value: "84"},
		{name: "p4_licensed_user_limit", value: "472"},
		{name: "p4_license_time_remaining", value: "19053002"},
		{name: "p4_license_support_expires", value: "1764892800"},
		{name: "p4_license_info", value: "1", labelName: "licenseInfo", labelValue: "none"},
	}
	assert.Equal(t, len(expected), len(p4m.metrics))
	tlogger.Debugf("Metrics: %q", p4m.metrics)
	compareMetricValues(t, expected, p4m.metrics)

}

func TestParseLicenseResponseReplacesPreviousValues(t *testing.T) {
	cfg := config.Config{}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	p4m.parseLicenseResponse([]string{
		"... licenseExpires 1790812800",
		"... licenseTimeRemaining 208424",
	})
	p4m.parseLicenseResponse([]string{
		"... isLicensed yes",
		"... userCount 728",
		"... supportExpires 1811721600",
	})

	assert.Equal(t, map[string]string{
		"isLicensed":     "yes",
		"userCount":      "728",
		"supportExpires": "1811721600",
	}, p4m.p4license)
}

func TestP4ConfigParsing(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.parseConfigShow([]string{
		"P4ROOT=/p4/1/root (-r)",
		"P4PORT=ssl:1999 (-p)",
		"P4JOURNAL=/p4/1/logs/journal (-J)",
		"P4LOG=/p4/1/logs/log (-L)",
		"P4TICKETS=/p4/1/.p4tickets",
		"P4TRUST=/p4/1/.p4trust",
		"security=4 (configure)",
		"monitor=2 (configure)",
		"journalPrefix=/p4/1/checkpoints/p4_1 (configure)",
		"filesys.P4ROOT.min=5G (configure)",
		"filesys.P4JOURNAL.min=5G (configure)",
		"filesys.depot.min=5G (configure)",
		"server.depot.root=/p4/1/depots (configure)",
		"server.extensions.dir=/p4/1/logs/p4-extensions (configure)",
		"serverlog.file.1=/p4/1/logs/auth.csv (configure)",
		"serverlog.file.3=/p4/1/logs/errors.csv (configure)",
		"serverlog.file.7=/p4/1/logs/events.csv (configure)",
		"serverlog.file.8=/p4/1/logs/integrity.csv (configure)",
		"serverlog.file.11=/p4/1/logs/triggers.csv (configure)",
		"serverlog.retain.1=21 (configure)",
		"serverlog.retain.3=21 (configure)",
		"serverlog.retain.7=21 (configure)",
		"serverlog.retain.8=21 (configure)",
		"serverlog.retain.11=21 (configure)"})
	assert.Equal(t, "/p4/1/logs/log", p4m.p4log)
	assert.Equal(t, "/p4/1/logs/journal", p4m.p4journal)
	assert.Equal(t, "/p4/1/logs/errors.csv", p4m.p4errorsCSV)
	assert.Equal(t, "/p4/1/checkpoints/p4_1", p4m.journalPrefix)
}

func TestP4MetricsFilesys(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.parseFilesys([]string{"filesys.P4ROOT.min=5G (configure)",
		"filesys.P4ROOT.min=250M (default)"})
	expected := metricValues{
		{name: "p4_filesys_min", value: "5368709120", labelName: "filesys", labelValue: "P4ROOT"},
	}
	tlogger.Debugf("Metrics: %q", p4m.metrics)
	compareMetricValues(t, expected, p4m.metrics)

	p4m = newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.parseFilesys([]string{"filesys.P4ROOT.min=250M (default)"})
	expected = metricValues{
		{name: "p4_filesys_min", value: "262144000", labelName: "filesys", labelValue: "P4ROOT"},
	}
	tlogger.Debugf("Metrics: %q", p4m.metrics)
	compareMetricValues(t, expected, p4m.metrics)

	p4m = newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.parseFilesys([]string{
		"filesys.P4ROOT.min=200M (configure)",
		"filesys.depot.min=10G (configure)",
		"filesys.P4JOURNAL.min=1G (configure)",
		"filesys.P4LOG.min=2G (configure)",
		"filesys.TEMP.min=500M (configure)",
	})
	expected = metricValues{
		{name: "p4_filesys_min", value: "209715200", labelName: "filesys", labelValue: "P4ROOT"},
		{name: "p4_filesys_min", value: "10737418240", labelName: "filesys", labelValue: "depot"},
		{name: "p4_filesys_min", value: "1073741824", labelName: "filesys", labelValue: "P4JOURNAL"},
		{name: "p4_filesys_min", value: "2147483648", labelName: "filesys", labelValue: "P4LOG"},
		{name: "p4_filesys_min", value: "524288000", labelName: "filesys", labelValue: "TEMP"},
	}
	tlogger.Debugf("Metrics: %q", p4m.metrics)
	compareMetricValues(t, expected, p4m.metrics)
	expString := `# HELP p4_filesys_min Minimum space for filesystem
# TYPE p4_filesys_min gauge
p4_filesys_min{filesys="depot"} 10737418240
p4_filesys_min{filesys="P4ROOT"} 209715200
p4_filesys_min{filesys="P4JOURNAL"} 1073741824
p4_filesys_min{filesys="P4LOG"} 2147483648
p4_filesys_min{filesys="TEMP"} 524288000
`
	buf := p4m.getCumulativeMetrics()
	tlogger.Debugf("Metrics: %q", buf)
	assert.Equal(t, expString, buf)
}

func TestP4MetricsServerMaxCommands(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.parseServerMaxCommands([]string{
		"server.maxcommands=100 (configure)",
		"server.maxcommands=200 (default)",
	})
	expected := metricValues{
		{name: "p4_server_maxcommands", value: "100"},
	}
	compareMetricValues(t, expected, p4m.metrics)

	p4m = newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.parseServerMaxCommands([]string{"server.maxcommands=200 (default)"})
	expected = metricValues{
		{name: "p4_server_maxcommands", value: "200"},
	}
	compareMetricValues(t, expected, p4m.metrics)
}

func TestScanDirectoryContents(t *testing.T) {
	directory := t.TempDir()
	now := time.Date(2026, time.October, 5, 12, 0, 0, 0, time.UTC)
	files := []struct {
		name string
		age  time.Duration
		size int
	}{
		{name: "recent", age: 30 * time.Minute, size: 10},
		{name: "daily", age: 2 * time.Hour, size: 20},
		{name: "weekly", age: 2 * 24 * time.Hour, size: 30},
		{name: "monthly", age: 14 * 24 * time.Hour, size: 40},
		{name: "old", age: 60 * 24 * time.Hour, size: 50},
	}
	for _, file := range files {
		filename := path.Join(directory, file.name)
		assert.NoError(t, os.WriteFile(filename, make([]byte, file.size), 0644))
		assert.NoError(t, os.Chtimes(filename, now.Add(-file.age), now.Add(-file.age)))
	}
	assert.NoError(t, os.Mkdir(path.Join(directory, "nested"), 0755))
	assert.NoError(t, os.WriteFile(path.Join(directory, "nested", "nested-file"), []byte("nested"), 0644))

	contents, err := scanDirectoryContents(directory, now)
	assert.NoError(t, err)
	assert.Equal(t, 6, contents.fileCount)
	assert.Equal(t, int64(156), contents.sizeBytes)
	assert.Equal(t, 60*24*time.Hour, contents.oldestAge)
	assert.Equal(t, [5]int{2, 1, 1, 1, 1}, contents.ageBuckets)
}

func TestRemoveStaleMetricsFiles(t *testing.T) {
	metricsDir := t.TempDir()
	cfg := config.Config{MetricsRoot: metricsDir, SDPInstance: "1"}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.serverID = "p4d_edge_hq"
	currentFile := path.Join(metricsDir, "p4_uptime-1-p4d_edge_hq.prom")
	staleFile := path.Join(metricsDir, "p4_uptime-1-p4d_edge_old.prom")
	otherInstanceFile := path.Join(metricsDir, "p4_uptime-2-p4d_edge_other.prom")
	unrelatedFile := path.Join(metricsDir, "p4_cmds-1-p4d_edge_old.prom")
	currentPullFile := path.Join(metricsDir, "pullq-1-p4d_edge_hq.out")
	stalePullFile := path.Join(metricsDir, "pullq-1-p4d_edge_old.out")
	otherInstancePullFile := path.Join(metricsDir, "pullq-2-p4d_edge_other.out")
	legacyPullFile := path.Join(metricsDir, "pullq.out")
	for _, filename := range []string{currentFile, staleFile, otherInstanceFile, unrelatedFile,
		currentPullFile, stalePullFile, otherInstancePullFile, legacyPullFile} {
		assert.NoError(t, os.WriteFile(filename, []byte("metrics\n"), 0o644))
	}

	assert.Equal(t, currentPullFile, p4m.outputFilename("pullq", ".out"))
	p4m.removeLegacyPullProcessingFiles()
	p4m.removeStaleMetricsFiles()

	assert.FileExists(t, currentFile)
	assert.NoFileExists(t, staleFile)
	assert.FileExists(t, otherInstanceFile)
	assert.FileExists(t, unrelatedFile)
	assert.FileExists(t, currentPullFile)
	assert.NoFileExists(t, stalePullFile)
	assert.FileExists(t, otherInstancePullFile)
	assert.NoFileExists(t, legacyPullFile)
}

func TestP4MetricsSchemaParsing(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	schemaLines := `
... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 0
... f_name f_eventtype

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 1
... f_name f_timestamp

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 2
... f_name f_timestamp2

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 3
... f_name f_date

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 4
... f_name f_pid

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 5
... f_name f_cmdident

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 6
... f_name f_serverid

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 7
... f_name f_cmdno

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 8
... f_name f_user

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 9
... f_name f_client

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 10
... f_name f_func

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 11
... f_name f_host

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 12
... f_name f_prog

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 13
... f_name f_version

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 14
... f_name f_args

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 15
... f_name f_cmdgroup

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 16
... f_name f_severity

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 17
... f_name f_subsys

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 18
... f_name f_subcode

... f_recordType 4
... f_recordVersion 58
... f_recordName Error
... f_field 19
... f_name f_text
`
	lines := strings.Split(schemaLines, "\n")
	p4m.setupErrorParsing(lines)
	assert.Equal(t, 16, p4m.indErrSeverity)
	assert.Equal(t, 17, p4m.indErrSubsys)
}

func TestP4MonitorParsing(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	monitorLines := `662053|swarm|I|swarm|00:03:41|IDLE
21104|p4|R|fred|01:03:41|sync
16578|p4d|I|svc_p4d_edge_CL1|00:04:26|IDLE
16647|p4d|I|svc_p4d_fs_brk|00:04:26|IDLE
21104|p4d|I|svc_p4d_fs_brk|00:04:40|IDLE
5505|p4d|I|svc_p4d_edge_CL1|00:04:49|IDLE
170076|p4d|I|svc_p4d_ha_chi|01:15:07|IDLE
2303|p4d|B|svc_master-1666|270:49:23|ldapsync
2304|p4d|B|svc_master-1666|270:49:23|admin`
	lines := strings.Split(monitorLines, "\n")
	assert.Equal(t, 3821, p4m.parseMonitorShow(lines).maxNonSvcTime)
}

func TestJournalLineParsing(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	p4m.parseJournalLine("@rv@ 8 @db.domain@ @workspace@ 99 @@")
	p4m.parseJournalLine("@pv@ 2 @db.revsx@ @//spec/client/foo@")
	p4m.parseJournalLine("@dv@ 1 @db.have@ @//depot/main/file@")
	p4m.parseJournalLine("@nx@ 2 1783328428 @62@ 1 0 0 0 0")    // ignored: not rv/pv/dv
	p4m.parseJournalLine("@rv@ 2 @serverlog.file.3@ @ignored@") // ignored: not db.* table

	assert.Equal(t, 1, p4m.journalMetrics[JournalMetric{Table: "domain", Action: "rv"}])
	assert.Equal(t, 1, p4m.journalMetrics[JournalMetric{Table: "revsx", Action: "pv"}])
	assert.Equal(t, 1, p4m.journalMetrics[JournalMetric{Table: "have", Action: "dv"}])

	longLine := "@rv@ 8 @db.domain@ @jenkins-master-squish-mac-suite_confirmation_bookmark_dialog@ 99 @@ @/var/jenkins_home/workspace/squish-mac-suite_confirmation_bookmark_dialog%40script@ @@ @@ @qtdev@"
	p4m.parseJournalLine(longLine)
	assert.Equal(t, 2, p4m.journalMetrics[JournalMetric{Table: "domain", Action: "rv"}])
}

func TestMonitorJournalActionsMetrics(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.dryrun = true
	p4m.journalMetrics[JournalMetric{Table: "domain", Action: "rv"}] = 4
	p4m.journalMetrics[JournalMetric{Table: "revsx", Action: "pv"}] = 3

	p4m.monitorJournalRecords()

	expected := metricValues{
		{name: "p4_journal_records_count", value: "4", labelName: "table", labelValue: "domain"},
		{name: "p4_journal_records_count", value: "3", labelName: "table", labelValue: "revsx"},
	}
	compareMetricValues(t, expected, p4m.metrics)
}

func TestShouldMonitorJournalByServiceType(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	p4m.p4info["Server services"] = "standard"
	assert.True(t, p4m.shouldMonitorJournal())

	p4m.p4info["Server services"] = "standby"
	assert.False(t, p4m.shouldMonitorJournal())

	p4m.p4info["Server services"] = "forwarding-standby"
	assert.False(t, p4m.shouldMonitorJournal())
}

func TestMonitorJournalRecordsSkippedForStandby(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	p4m.dryrun = true
	p4m.p4info["Server services"] = "standby"
	p4m.journalMetrics[JournalMetric{Table: "domain", Action: "rv"}] = 4

	p4m.monitorJournalRecords()

	assert.Equal(t, 0, len(p4m.metrics))
}

func TestP4PullParsing(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	pullLines := `... replicaTransfersActive 0
... replicaTransfersTotal 169
... replicaBytesActive 0
... replicaBytesTotal 460828016
... replicaOldestChange 0`

	lines := strings.Split(pullLines, "\n")
	transfersTotal, bytesTotal := p4m.getPullTransfersAndBytes(lines)
	assert.Equal(t, int64(169), transfersTotal)
	assert.Equal(t, int64(460828016), bytesTotal)

	pullLines = `... replicaTransfersActive 0
... replicaTransfersTotal 0
... replicaBytesActive 0
... replicaBytesTotal 0
... replicaOldestChange 0`

	lines = strings.Split(pullLines, "\n")
	transfersTotal, bytesTotal = p4m.getPullTransfersAndBytes(lines)
	assert.Equal(t, int64(0), transfersTotal)
	assert.Equal(t, int64(0), bytesTotal)
}

func TestVerifyParsing(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	verifyLines := `
Summary of Errors by Type:
   Submitted File Errors:          4
   Spec Depot Errors:              3
   Unload Depot Errors:            2
   Total Non-Shelve Errors:        9 (sum of error types listed above)

   Shelved Changes with Errors:    1

A total of 1688 'p4 verify' commands were executed.
`

	lines := strings.Split(verifyLines, "\n")
	p4m.parseVerifyLog(lines)
	assert.Equal(t, int64(4), p4m.verifyErrsSubmitted)
	assert.Equal(t, int64(3), p4m.verifyErrsSpec)
	assert.Equal(t, int64(2), p4m.verifyErrsUnload)
	assert.Equal(t, int64(1), p4m.verifyErrsShelved)

	verifyLines = `
Status: OK: All scanned depots verified OK.
	
	A total of 1688 'p4 verify' commands were executed.
	`

	lines = strings.Split(verifyLines, "\n")
	p4m.parseVerifyLog(lines)
	assert.Equal(t, int64(0), p4m.verifyErrsSubmitted)
	assert.Equal(t, int64(0), p4m.verifyErrsSpec)
	assert.Equal(t, int64(0), p4m.verifyErrsUnload)
	assert.Equal(t, int64(0), p4m.verifyErrsShelved)

	verifyLines = `
Status: OK: All scanned depots verified OK.

Time: Completed verifications at Tue Apr  8 11:56:23 UTC 2025, taking 1 hours 2 minutes 3 seconds.
`
	lines = strings.Split(verifyLines, "\n")
	p4m.parseVerifyLog(lines)
	assert.Equal(t, int64(0), p4m.verifyErrsSubmitted)
	assert.Equal(t, int64(0), p4m.verifyErrsSpec)
	assert.Equal(t, int64(0), p4m.verifyErrsUnload)
	assert.Equal(t, int64(0), p4m.verifyErrsShelved)
	assert.Equal(t, 1*3600+2*60+3, p4m.verifyDuration)

}

func TestDiskspaceParsing(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	dsLines := `P4ROOT (type ext4 mounted on /hxmetadata) : 100.3G free, 273.2G used, 35G total (73% full)
P4JOURNAL (type ext4 mounted on /hxlogs) : 48.6G free, 26G used, 78.6G total (34% full)
P4LOG (type ext4 mounted on /hxlogs) : 48.6G free, 26G used, 78.6G total (34% full)
TEMP (type ext4 mounted on /hxlogs) : 48.6G free, 26G used, 78.6G total (34% full)
journalPrefix (type xfs mounted on /hxdepots) : 795.5G free, 7T used, 7.8T total (90% full)
serverlog.file.1 (type ext4 mounted on /hxlogs) : 2.3M free, 56K used, 1G total (34% full)
`

	lines := strings.Split(dsLines, "\n")
	vols, err := p4m.parseDiskspace(lines)
	assert.NoError(t, err)

	var keys []string
	for k := range vols {
		keys = append(keys, k)
	}
	expected := []string{"P4ROOT", "P4JOURNAL", "P4LOG", "TEMP", "journalPrefix", "serverlog.file.1"}
	sort.Strings(keys)
	sort.Strings(expected)
	if !reflect.DeepEqual(keys, expected) {
		t.Errorf("Expected keys %v, but got %v", expected, keys)
	}

	assert.Equal(t, int64(107696304947), vols["P4ROOT"].Free)
	assert.Equal(t, int64(293346266316), vols["P4ROOT"].Used)
	assert.Equal(t, int64(37580963840), vols["P4ROOT"].Total)
	assert.Equal(t, int(73), vols["P4ROOT"].PercentFull)

	assert.Equal(t, int64(2411724), vols["serverlog.file.1"].Free)
	assert.Equal(t, int64(57344), vols["serverlog.file.1"].Used)
	assert.Equal(t, int64(1073741824), vols["serverlog.file.1"].Total)
	assert.Equal(t, int(34), vols["serverlog.file.1"].PercentFull)

	volume, err := p4m.parseVolumeInfo("P4ROOT (type xfs) : 64.3G free, 185.7G used, 249.9G total (74% full)")
	assert.NoError(t, err)
	assert.Equal(t, "P4ROOT", volume.Name)
	assert.Equal(t, "xfs", volume.Type)
	assert.Empty(t, volume.MountPoint)
	assert.Equal(t, int64(69041599283), volume.Free)
	assert.Equal(t, int64(199393856716), volume.Used)
	assert.Equal(t, int64(268328081817), volume.Total)
	assert.Equal(t, 74, volume.PercentFull)
}

func TestDiskspaceParsingWindows(t *testing.T) {
	cfg := config.Config{}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	lines := []string{
		"P4ROOT (type NTFS) : 27.9T free, 865.5M used, 27.9T total (0% full)",
		"P4JOURNAL (type NTFS) : 27.9T free, 865.5M used, 27.9T total (0% full)",
		"P4LOG (type NTFS) : 27.9T free, 865.5M used, 27.9T total (0% full)",
		"TEMP (type NTFS) : 411.8G free, 34.4G used, 446.2G total (7% full)",
		"streams_depot (type NTFS) : 27.9T free, 865.5M used, 27.9T total (0% full)",
	}

	volumes, err := p4m.parseDiskspace(lines)
	assert.NoError(t, err)
	assert.Len(t, volumes, len(lines))
	assert.Equal(t, "NTFS", volumes["P4ROOT"].Type)
	assert.Empty(t, volumes["P4ROOT"].MountPoint)
	assert.Equal(t, int64(30676374414950), volumes["P4ROOT"].Free)
	assert.Equal(t, 7, volumes["TEMP"].PercentFull)
}

type SwarmTest struct {
	statusCode      int
	taskResponse    *SwarmTaskResponse
	versionResponse *SwarmVersionResponse
}

func TestSwarmProcessing(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)

	testCases := []SwarmTest{
		{
			statusCode:   http.StatusOK,
			taskResponse: &SwarmTaskResponse{Tasks: 1, FutureTasks: 2, Workers: 3, MaxWorkers: 4},
		},
		{
			statusCode:      http.StatusOK,
			versionResponse: &SwarmVersionResponse{Version: `SWARM\/2024.6\/2701191 (2025\/01\/07)`},
		},
	}

	ind := 0
	{
		// Create a test server
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			// Return the result as requested
			tc := testCases[ind]
			ind += 1
			w.WriteHeader(tc.statusCode)
			// If it's a successful case, return the mock response
			if tc.statusCode == http.StatusOK {
				w.Header().Set("Content-Type", "application/json")
				// Assume one or the other!
				if tc.taskResponse != nil {
					json.NewEncoder(w).Encode(tc.taskResponse)
				} else {
					json.NewEncoder(w).Encode(tc.versionResponse)
				}
			}
		}))
		defer server.Close()

		p4m.getSwarmMetrics(server.URL, "user", "ticket") // Dummy call
	}
	expected := metricValues{
		{name: "p4_swarm_future_tasks", value: "2"},
		{name: "p4_swarm_workers", value: "3"},
		{name: "p4_swarm_max_workers", value: "4"},
		{name: "p4_swarm_error", value: "0"},
		{name: "p4_swarm_authorized", value: "1"},
		{name: "p4_swarm_tasks", value: "1"},
		{name: "p4_swarm_version", value: "1", labelName: "version", labelValue: "SWARM/2024.6/2701191 (2025/01/07)"},
	}
	tlogger.Debugf("Metrics: %q", p4m.metrics)
	compareMetricValues(t, expected, p4m.metrics)
}

func TestSwarmProcessingError(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	testCases := []SwarmTest{
		{
			statusCode:   http.StatusGatewayTimeout,
			taskResponse: &SwarmTaskResponse{Tasks: 1, FutureTasks: 2, Workers: 3, MaxWorkers: 4},
		},
		{
			statusCode:      http.StatusGatewayTimeout,
			versionResponse: &SwarmVersionResponse{Version: `SWARM\/2024.6\/2701191 (2025\/01\/07)`},
		},
	}

	ind := 0
	{
		// Create a test server
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			// Return the result as requested
			tc := testCases[ind]
			ind += 1
			w.WriteHeader(tc.statusCode)
			// If it's a successful case, return the mock response
			if tc.statusCode == http.StatusOK {
				w.Header().Set("Content-Type", "application/json")
				// Assume one or the other!
				if tc.taskResponse != nil {
					json.NewEncoder(w).Encode(tc.taskResponse)
				} else {
					json.NewEncoder(w).Encode(tc.versionResponse)
				}
			}
		}))
		defer server.Close()

		p4m.getSwarmMetrics(server.URL, "user", "ticket") // Dummy call
	}
	expected := metricValues{
		{name: "p4_swarm_error", value: "1"},
		{name: "p4_swarm_authorized", value: "0"},
		{name: "p4_swarm_future_tasks", value: "0"},
		{name: "p4_swarm_workers", value: "0"},
		{name: "p4_swarm_max_workers", value: "0"},
		{name: "p4_swarm_tasks", value: "0"},
	}
	tlogger.Debugf("Metrics: %q", p4m.metrics)
	compareMetricValues(t, expected, p4m.metrics)
}

func TestSwarmProcessingUnauth(t *testing.T) {
	cfg := config.Config{}
	initLogger()
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	testCases := []SwarmTest{
		{
			statusCode:   http.StatusUnauthorized,
			taskResponse: &SwarmTaskResponse{},
		},
		{
			statusCode:      http.StatusOK,
			versionResponse: &SwarmVersionResponse{Version: `SWARM\/2024.6\/2701191 (2025\/01\/07)`},
		},
	}

	ind := 0
	{
		// Create a test server
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			// Return the result as requested
			tc := testCases[ind]
			ind += 1
			w.WriteHeader(tc.statusCode)
			// If it's a successful case, return the mock response
			if tc.statusCode == http.StatusOK {
				w.Header().Set("Content-Type", "application/json")
				// Assume one or the other!
				if tc.taskResponse != nil {
					json.NewEncoder(w).Encode(tc.taskResponse)
				} else {
					json.NewEncoder(w).Encode(tc.versionResponse)
				}
			}
		}))
		defer server.Close()

		p4m.getSwarmMetrics(server.URL, "user", "ticket") // Dummy call
	}
	expected := metricValues{
		{name: "p4_swarm_error", value: "0"},
		{name: "p4_swarm_authorized", value: "0"},
		{name: "p4_swarm_future_tasks", value: "0"},
		{name: "p4_swarm_workers", value: "0"},
		{name: "p4_swarm_max_workers", value: "0"},
		{name: "p4_swarm_tasks", value: "0"},
		{name: "p4_swarm_version", value: "1", labelName: "version", labelValue: "SWARM/2024.6/2701191 (2025/01/07)"},
	}
	tlogger.Debugf("Metrics: %q", p4m.metrics)
	compareMetricValues(t, expected, p4m.metrics)
}

func TestParseMonitorShow(t *testing.T) {
	initLogger()

	testCases := []struct {
		name               string
		monitorOutput      []string
		monitorGroups      []config.MonitorGroup
		monitorIgnore      string
		expectedCmds       map[string]int
		expectedUsers      map[string]int
		expectedStates     map[string]int
		expectedGroups     map[string]int
		expectedRuntime    map[string]int
		expectedMaxRuntime map[string]int
		expectedMaxTime    int
	}{
		{
			name: "basic parsing",
			monitorOutput: []string{
				"12345|test-program|R|alice|00:00:05|sync",
				"12346|test-program|R|bob|00:00:10|edit",
				"12347|test-program|I|charlie|00:00:15|IDLE",
			},
			expectedCmds: map[string]int{
				"sync": 1,
				"edit": 1,
				"IDLE": 1,
			},
			expectedUsers: map[string]int{
				"alice":   1,
				"bob":     1,
				"charlie": 1,
			},
			expectedStates: map[string]int{
				"R": 2,
				"I": 1,
			},
			expectedGroups:     map[string]int{},
			expectedRuntime:    map[string]int{},
			expectedMaxRuntime: map[string]int{},
			expectedMaxTime:    15,
		},
		{
			name: "with monitor groups",
			monitorOutput: []string{
				"12345|test-program|R|alice|00:00:05|sync",
				"12346|test-program|R|bob|00:00:10|transmit",
				"12347|test-program|I|charlie|00:00:15|IDLE",
				"12348|test-program|R|dave|00:00:20|unshelve",
			},
			monitorGroups: []config.MonitorGroup{
				{Commands: "sync|transmit", Label: "sync_transmit"},
				{Commands: "shelve|unshelve", Label: "shelf_ops"},
			},
			expectedCmds: map[string]int{
				"sync":     1,
				"transmit": 1,
				"IDLE":     1,
				"unshelve": 1,
			},
			expectedUsers: map[string]int{
				"alice":   1,
				"bob":     1,
				"charlie": 1,
				"dave":    1,
			},
			expectedStates: map[string]int{
				"R": 3,
				"I": 1,
			},
			expectedGroups: map[string]int{
				"sync_transmit": 2, // sync R + transmit R
				"shelf_ops":     1, // only unshelve R (I not counted)
			},
			expectedRuntime: map[string]int{
				"sync_transmit": 15, // 5 + 10
				"shelf_ops":     20, // only unshelve (20), I not counted
			},
			expectedMaxRuntime: map[string]int{
				"sync_transmit": 10, // max(5, 10)
				"shelf_ops":     20, // only unshelve
			},
			expectedMaxTime: 20,
		},
		{
			name: "with monitor ignore",
			monitorOutput: []string{
				"12345|test-program|R|alice|00:00:05|sync",
				"12346|test-program|R|svc|00:10:00|ldapsync",
				"12347|test-program|I|charlie|00:00:15|IDLE",
			},
			monitorIgnore: "ldapsync",
			monitorGroups: []config.MonitorGroup{
				{Commands: ".*", Label: "other"},
			},
			expectedCmds: map[string]int{
				"sync":     1,
				"ldapsync": 1,
				"IDLE":     1,
			},
			expectedUsers: map[string]int{
				"alice":   1,
				"svc":     1,
				"charlie": 1,
			},
			expectedStates: map[string]int{
				"R": 2,
				"I": 1,
			},
			expectedGroups: map[string]int{
				"other": 1, // only sync (R), IDLE is I, ldapsync is ignored
			},
			expectedRuntime: map[string]int{
				"other": 5, // only sync (5), IDLE is I, ldapsync is ignored
			},
			expectedMaxRuntime: map[string]int{
				"other": 5, // only sync, shelve is I, ldapsync is ignored
			},
			expectedMaxTime: 600,
		},
		{
			name:               "empty output",
			monitorOutput:      []string{},
			expectedCmds:       map[string]int{},
			expectedUsers:      map[string]int{},
			expectedStates:     map[string]int{},
			expectedGroups:     map[string]int{},
			expectedRuntime:    map[string]int{},
			expectedMaxRuntime: map[string]int{},
			expectedMaxTime:    0,
		},
		{
			name: "malformed lines ignored",
			monitorOutput: []string{
				"12345|test-program|R|alice|00:00:05|sync",
				"incomplete line",
				"12346 R bob",
				"12347|test-program|R|charlie|00:00:10|edit",
			},
			expectedCmds: map[string]int{
				"sync": 1,
				"edit": 1,
			},
			expectedUsers: map[string]int{
				"alice":   1,
				"charlie": 1,
			},
			expectedStates: map[string]int{
				"R": 2,
			},
			expectedGroups:     map[string]int{},
			expectedRuntime:    map[string]int{},
			expectedMaxRuntime: map[string]int{},
			expectedMaxTime:    10,
		},
		{
			name: "state filtering - only R processes grouped",
			monitorOutput: []string{
				"12345|test-program|R|alice|00:00:05|sync",
				"12346|test-program|B|bob|00:00:10|sync",     // Background - not counted
				"12347|test-program|I|charlie|00:00:15|IDLE", // Idle - not counted
				"12348|test-program|R|dave|00:00:20|edit",
				"12349|test-program|B|eve|00:00:25|edit", // Background - not counted
			},
			monitorGroups: []config.MonitorGroup{
				{Commands: "sync", Label: "sync_group"},
				{Commands: "edit", Label: "edit_group"},
			},
			expectedCmds: map[string]int{
				"sync": 2,
				"edit": 2,
				"IDLE": 1,
			},
			expectedUsers: map[string]int{
				"alice":   1,
				"bob":     1,
				"charlie": 1,
				"dave":    1,
				"eve":     1,
			},
			expectedStates: map[string]int{
				"R": 2,
				"B": 2,
				"I": 1,
			},
			expectedGroups: map[string]int{
				"sync_group": 1, // only alice's sync (R)
				"edit_group": 1, // only dave's edit (R)
			},
			expectedRuntime: map[string]int{
				"sync_group": 5,  // only alice's sync
				"edit_group": 20, // only dave's edit
			},
			expectedMaxRuntime: map[string]int{
				"sync_group": 5,  // only alice's sync
				"edit_group": 20, // only dave's edit
			},
			expectedMaxTime: 25, // eve's blocked edit is max
		},
		{
			name: "larger output with various states and groups",
			monitorOutput: []string{
				"208188|test-program|R|p4sdp|00:00:00|monitor",
				"208182|test-program|R|ecagent|00:00:01|client",
				"1152895|test-program|R|svc_p4d_ha_chi|00:00:01|rmt-Journal",
				"208137|test-program|R|qtdev|00:00:03|transmit",
				"208015|test-program|R|qtdev|00:00:04|sync",
				"208026|test-program|R|qtdev|00:00:04|transmit",
				"208029|test-program|R|qtdev|00:00:04|transmit",
				"208030|test-program|R|qtdev|00:00:04|transmit",
				"4055366|test-program|R|fred|100:47:20|dm-SubmitChange",
			},
			monitorGroups: []config.MonitorGroup{
				{Commands: "^rmt.*", Label: "rmt_group"},
				{Commands: "sync|transmit", Label: "sync_group"},
				{Commands: ".*", Label: "other_group"},
			},
			expectedCmds: map[string]int{
				"client":          1,
				"dm-SubmitChange": 1,
				"monitor":         1,
				"rmt-Journal":     1,
				"sync":            1,
				"transmit":        4,
			},
			expectedUsers: map[string]int{
				"ecagent":        1,
				"fred":           1,
				"p4sdp":          1,
				"qtdev":          5,
				"svc_p4d_ha_chi": 1,
			},
			expectedStates: map[string]int{
				"R": 9,
			},
			expectedGroups: map[string]int{
				"other_group": 3,
				"rmt_group":   1,
				"sync_group":  5,
			},
			expectedRuntime: map[string]int{
				"other_group": 362841, // monitor (0) + client (1) + dm-SubmitChange (100 * 3600 + 47 * 60 + 20 = 362840)
				"rmt_group":   1,
				"sync_group":  19,
			},
			expectedMaxRuntime: map[string]int{
				"other_group": 362840,
				"rmt_group":   1,
				"sync_group":  4,
			},
			expectedMaxTime: 362840, // dm-SubmitChange is max
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := &config.Config{
				MonitorGroups: tc.monitorGroups,
			}

			// Compile monitor ignore regex if specified
			if tc.monitorIgnore != "" {
				cfg.MonitorIgnore = tc.monitorIgnore
				re, err := regexp.Compile(tc.monitorIgnore)
				assert.NoError(t, err)
				cfg.MonitorIgnoreRe = re
			}

			// Compile monitor group regexes
			for i := range cfg.MonitorGroups {
				re, err := regexp.Compile(cfg.MonitorGroups[i].Commands)
				assert.NoError(t, err)
				cfg.MonitorGroups[i].ReCommands = re
			}

			env := map[string]string{}
			p4m := newP4MonitorMetrics(cfg, &env, tlogger)

			result := p4m.parseMonitorShow(tc.monitorOutput)

			// Verify command counts
			assert.Equal(t, tc.expectedCmds, result.cmdCounts, "cmdCounts mismatch")

			// Verify user counts
			assert.Equal(t, tc.expectedUsers, result.userCounts, "userCounts mismatch")

			// Verify state counts
			assert.Equal(t, tc.expectedStates, result.stateCounts, "stateCounts mismatch")

			// Verify group counts
			assert.Equal(t, tc.expectedGroups, result.groupCounts, "groupCounts mismatch")

			// Verify group runtime
			assert.Equal(t, tc.expectedRuntime, result.groupRuntime, "groupRuntime mismatch")

			// Verify group max runtime
			assert.Equal(t, tc.expectedMaxRuntime, result.groupMaxRuntime, "groupMaxRuntime mismatch")

			// Verify max time
			assert.Equal(t, tc.expectedMaxTime, result.maxNonSvcTime, "maxNonSvcTime mismatch")
		})
	}
}

func TestFormattedMonitorParsing(t *testing.T) {
	cfg := config.Config{}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
	result := p4m.parseMonitorShow([]string{
		" 853466 | jenkins.p4-plugin/1.15.1/Linux (brokered) | R | jteam  | 00:00:25 | sync ",
		"853543|jenkins.p4-plugin/1.15.1/Linux|R|jteam|00:00:24|transmit",
		"853714|P4 Code Review/2026.4 (brokered)|I|swarm |00:00:15|IDLE",
		"1813162|p4d/2026.2|R|svc_p4d_ha_chi|270:49:23|rmt-Journal",
		"1913405|P4-MCP-Server [PY3.12.0/P4PY2026.1/API2026.1/2972966]/0.0.0 (brokered)|I|pvincent |64:38:36|IDLE",
		"3705204||T|user|02:02:27|IDLE",
		"bad|prog|R|alice|00:00:01|sync",
		"1|prog|R|alice|00:00:01|sync|extra",
	})
	assert.Equal(t, map[string]int{
		"jenkins.p4-plugin/1.15.1/Linux": 2,
		"P4 Code Review/2026.4":          1,
		"p4d/2026.2":                     1,
		"P4-MCP-Server [PY3.12.0/P4PY2026.1/API2026.1/2972966]/0.0.0": 1,
		"": 1,
	}, result.progCounts)
	assert.Equal(t, MonitorProcess{Pid: 853466, Prog: "jenkins.p4-plugin/1.15.1/Linux", State: "R", User: "jteam", TimeSeconds: 25, Cmd: "sync"}, result.processes[0])
	assert.Equal(t, 64*3600+38*60+36, result.maxNonSvcTime)
	assert.Equal(t, map[string]int{"R": 3, "I": 2, "T": 1}, result.stateCounts)
}

func TestMonitorCommandHelper(t *testing.T) {
	index := -1
	for i, arg := range os.Args {
		if arg == "--" {
			index = i
			break
		}
	}
	if index == -1 {
		return
	}
	want := []string{"-F", "%id%|%prog%|%runstate%|%user%|%elapsed%|%function%", "monitor", "show", "-ale"}
	if !reflect.DeepEqual(os.Args[index+1:], want) {
		fmt.Fprintf(os.Stderr, "unexpected monitor arguments: %q\n", os.Args[index+1:])
		os.Exit(2)
	}
	fmt.Println(`1|client "test"\path (brokered)|R|alice |00:00:05|sync`)
	fmt.Println(`2|client "test"\path|I|alice |00:00:10|IDLE`)
	fmt.Println(`3||T|bob|00:00:12|edit`)
	os.Exit(0)
}

func TestMonitorProcessProgramMetric(t *testing.T) {
	for _, enabled := range []bool{true, false} {
		t.Run(fmt.Sprintf("enabled=%t", enabled), func(t *testing.T) {
			cfg := config.Config{CmdsByProg: enabled, CmdsByUser: true, MetricsRoot: t.TempDir()}
			env := map[string]string{}
			p4m := newP4MonitorMetrics(&cfg, &env, tlogger)
			p4m.p4Cmd = fmt.Sprintf("%q -test.run=^TestMonitorCommandHelper$ --", os.Args[0])
			p4m.dryrun = true
			p4m.monitorProcesses()
			output := p4m.getCumulativeMetrics()
			assert.Contains(t, output, `p4_monitor_by_cmd{cmd="sync"} 1`)
			assert.Contains(t, output, `p4_monitor_by_user{user="alice"} 2`)
			assert.Contains(t, output, `p4_monitor_max_cmd_time{} 12`)
			if enabled {
				assert.Contains(t, output, `p4_monitor_by_prog{prog="client \"test\"\\path"} 2`)
				assert.Contains(t, output, `p4_monitor_by_prog{prog=""} 1`)
			} else {
				assert.NotContains(t, output, "p4_monitor_by_prog")
			}
		})
	}
}

// FakeMemReader is a mock implementation of MemReader for testing
type FakeMemReader struct {
	RSSByPid    map[int]int64
	TotalMemory int64
}

func (f *FakeMemReader) GetPIDRSSBytes(pid int) (int64, error) {
	if rss, ok := f.RSSByPid[pid]; ok {
		return rss, nil
	}
	return 0, fmt.Errorf("PID %d not in fake reader", pid)
}

func (f *FakeMemReader) GetMemTotalBytes() (int64, error) {
	if f.TotalMemory > 0 {
		return f.TotalMemory, nil
	}
	return 0, fmt.Errorf("total memory not set in fake reader")
}

// TestEvaluateMemLimits tests the evaluateMemLimits function with various scenarios
func TestEvaluateMemLimits(t *testing.T) {
	initLogger()

	type testCase struct {
		name             string
		processes        []MonitorProcess
		memLimits        *config.MemLimits
		memReader        MemReader
		expectKills      int
		expectCmds       map[string]bool
		expectUsers      map[string]bool
		expectedKillPIDs []int
	}

	tests := []testCase{
		{
			name:        "no_memlimits_configured",
			processes:   []MonitorProcess{},
			memLimits:   nil,
			memReader:   &FakeMemReader{TotalMemory: 1000 * 1024 * 1024},
			expectKills: 0,
		},
		{
			name:      "no_running_processes",
			processes: []MonitorProcess{},
			memLimits: &config.MemLimits{
				Enabled: true,
				Groups: []config.MemLimitGroup{
					{
						Description:         "test_group",
						Users:               ".*",
						ReUsers:             regexp.MustCompile(".*"),
						CmdMaxPercentageInt: 10,
					},
				},
			},
			memReader:   &FakeMemReader{TotalMemory: 1000 * 1024 * 1024},
			expectKills: 0,
		},
		{
			name: "single_process_under_limit",
			processes: []MonitorProcess{
				{Pid: 100, State: "R", User: "alice", Cmd: "sync"},
			},
			memLimits: &config.MemLimits{
				Enabled:         true,
				ReCandidateCmds: regexp.MustCompile(".*"),
				Groups: []config.MemLimitGroup{
					{
						Description:         "test_group",
						Users:               ".*",
						ReUsers:             regexp.MustCompile(".*"),
						CmdMaxPercentageInt: 10,
					},
				},
			},
			memReader: &FakeMemReader{
				RSSByPid:    map[int]int64{100: 50 * 1024 * 1024},
				TotalMemory: 1000 * 1024 * 1024, // 5% usage - under 10% limit
			},
			expectKills: 0,
		},
		{
			name: "single_process_exceeds_cmd_percentage_limit",
			processes: []MonitorProcess{
				{Pid: 100, State: "R", User: "alice", Cmd: "sync"},
			},
			memLimits: &config.MemLimits{
				Enabled:         true,
				ReCandidateCmds: regexp.MustCompile(".*"),
				Groups: []config.MemLimitGroup{
					{
						Description:         "test_group",
						Users:               ".*",
						ReUsers:             regexp.MustCompile(".*"),
						CmdMaxPercentageInt: 10,
					},
				},
			},
			memReader: &FakeMemReader{
				RSSByPid:    map[int]int64{100: 150 * 1024 * 1024},
				TotalMemory: 1000 * 1024 * 1024, // 15% usage - exceeds 10% limit
			},
			expectKills: 1,
			expectCmds:  map[string]bool{"sync": true},
		},
		{
			name: "single_process_exceeds_cmd_value_limit",
			processes: []MonitorProcess{
				{Pid: 100, State: "R", User: "alice", Cmd: "dbdump"},
			},
			memLimits: &config.MemLimits{
				Enabled:         true,
				ReCandidateCmds: regexp.MustCompile(".*"),
				Groups: []config.MemLimitGroup{
					{
						Description:    "test_group",
						Users:          ".*",
						ReUsers:        regexp.MustCompile(".*"),
						CmdMaxValueInt: 100 * 1024 * 1024, // 100 MB limit
					},
				},
			},
			memReader: &FakeMemReader{
				RSSByPid:    map[int]int64{100: 150 * 1024 * 1024}, // 150 MB usage
				TotalMemory: 1000 * 1024 * 1024,
			},
			expectKills: 1,
			expectCmds:  map[string]bool{"dbdump": true},
		},
		{
			name: "multiple_processes_user_cumulative_limit",
			processes: []MonitorProcess{
				{Pid: 100, State: "R", User: "alice", TimeSeconds: 10, Cmd: "sync"},
				{Pid: 101, State: "R", User: "alice", TimeSeconds: 100, Cmd: "edit"},
				{Pid: 102, State: "R", User: "bob", TimeSeconds: 20, Cmd: "sync"},
			},
			memLimits: &config.MemLimits{
				Enabled:         true,
				CandidateCmds:   "sync", // only read commands eligible to be killed
				ReCandidateCmds: regexp.MustCompile("^sync$"),
				Groups: []config.MemLimitGroup{
					{
						Description:                    "test_group",
						Users:                          "alice",
						ReUsers:                        regexp.MustCompile("alice"),
						UserCumulativeMaxPercentageInt: 15, // 15% limit for alice
					},
				},
			},
			memReader: &FakeMemReader{
				RSSByPid: map[int]int64{
					100: 80 * 1024 * 1024, // alice: 80+90=170 MB (17%)
					101: 90 * 1024 * 1024,
					102: 50 * 1024 * 1024, // bob: 50 MB (5%)
				},
				TotalMemory: 1000 * 1024 * 1024,
			},
			expectKills:      1,
			expectUsers:      map[string]bool{"alice": true},
			expectedKillPIDs: []int{100},
		},
		{
			name: "user_cumulative_longest_running_first_minimal_kills",
			processes: []MonitorProcess{
				{Pid: 200, State: "R", User: "alice", TimeSeconds: 300, Cmd: "sync"},
				{Pid: 201, State: "R", User: "alice", TimeSeconds: 200, Cmd: "edit"},
				{Pid: 202, State: "R", User: "alice", TimeSeconds: 100, Cmd: "submit"},
			},
			memLimits: &config.MemLimits{
				Enabled:         true,
				CandidateCmds:   "sync", // only read commands eligible to be killed
				ReCandidateCmds: regexp.MustCompile("^sync$"),
				Groups: []config.MemLimitGroup{
					{
						Description:                    "test_group",
						Users:                          "alice",
						ReUsers:                        regexp.MustCompile("alice"),
						UserCumulativeMaxPercentageInt: 10,
					},
				},
			},
			memReader: &FakeMemReader{
				RSSByPid: map[int]int64{
					200: 30 * 1024 * 1024,
					201: 40 * 1024 * 1024,
					202: 60 * 1024 * 1024,
				},
				TotalMemory: 1000 * 1024 * 1024,
			},
			expectKills:      1,
			expectUsers:      map[string]bool{"alice": true},
			expectedKillPIDs: []int{200},
		},
		{
			name: "user_cumulative_respects_individual_limit_kills",
			processes: []MonitorProcess{
				{Pid: 300, State: "R", User: "alice", TimeSeconds: 10, Cmd: "sync"},
				{Pid: 301, State: "R", User: "alice", TimeSeconds: 300, Cmd: "edit"},
				{Pid: 302, State: "R", User: "alice", TimeSeconds: 200, Cmd: "submit"},
			},
			memLimits: &config.MemLimits{
				Enabled:         true,
				CandidateCmds:   "sync", // only read commands eligible to be killed
				ReCandidateCmds: regexp.MustCompile("^sync$"),
				Groups: []config.MemLimitGroup{
					{
						Description:                    "test_group",
						Users:                          "alice",
						ReUsers:                        regexp.MustCompile("alice"),
						CmdMaxPercentageInt:            8,
						UserCumulativeMaxPercentageInt: 10,
					},
				},
			},
			memReader: &FakeMemReader{
				RSSByPid: map[int]int64{
					300: 90 * 1024 * 1024,
					301: 40 * 1024 * 1024,
					302: 30 * 1024 * 1024,
				},
				TotalMemory: 1000 * 1024 * 1024,
			},
			expectKills:      1,
			expectUsers:      map[string]bool{"alice": true},
			expectedKillPIDs: []int{300},
		},
		{
			name: "process_not_running",
			processes: []MonitorProcess{
				{Pid: 100, State: "S", User: "alice", Cmd: "sync"}, // Sleeping, not running
			},
			memLimits: &config.MemLimits{
				Enabled:         true,
				ReCandidateCmds: regexp.MustCompile(".*"),
				Groups: []config.MemLimitGroup{
					{
						Description:         "test_group",
						Users:               ".*",
						ReUsers:             regexp.MustCompile(".*"),
						CmdMaxPercentageInt: 1, // Very low limit
					},
				},
			},
			memReader: &FakeMemReader{
				RSSByPid:    map[int]int64{100: 500 * 1024 * 1024},
				TotalMemory: 1000 * 1024 * 1024,
			},
			expectKills: 0, // Should not kill sleeping processes
		},
		{
			name: "candidate_cmd_filter",
			processes: []MonitorProcess{
				{Pid: 100, State: "R", User: "alice", Cmd: "sync"},
				{Pid: 101, State: "R", User: "alice", Cmd: "edit"},
			},
			memLimits: &config.MemLimits{
				Enabled:         true,
				CandidateCmds:   "sync", // Only sync
				ReCandidateCmds: regexp.MustCompile("^sync$"),
				Groups: []config.MemLimitGroup{
					{
						Description:         "test_group",
						Users:               ".*",
						ReUsers:             regexp.MustCompile(".*"),
						CmdMaxPercentageInt: 5, // 5% limit
					},
				},
			},
			memReader: &FakeMemReader{
				RSSByPid: map[int]int64{
					100: 150 * 1024 * 1024, // sync: 15% - exceeds limit
					101: 150 * 1024 * 1024, // edit: 15% - but not a candidate
				},
				TotalMemory: 1000 * 1024 * 1024,
			},
			expectKills: 1, // Only sync should be killed
			expectCmds:  map[string]bool{"sync": true},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			eval, err := evaluateMemLimits(tc.processes, tc.memLimits, tc.memReader, tlogger)
			assert.NoError(t, err)
			assert.NotNil(t, eval)

			assert.Equal(t, tc.expectKills, len(eval.KillCandidates), "kill count mismatch")

			if tc.expectCmds != nil {
				for _, kill := range eval.KillCandidates {
					assert.True(t, tc.expectCmds[kill.Cmd], "unexpected cmd killed: %s", kill.Cmd)
				}
			}

			if tc.expectUsers != nil {
				for _, kill := range eval.KillCandidates {
					assert.True(t, tc.expectUsers[kill.User], "unexpected user killed: %s", kill.User)
				}
			}

			if tc.expectedKillPIDs != nil {
				gotPIDs := make([]int, 0, len(eval.KillCandidates))
				for _, kill := range eval.KillCandidates {
					gotPIDs = append(gotPIDs, kill.Pid)
				}
				assert.Equal(t, tc.expectedKillPIDs, gotPIDs, "kill PID order mismatch")
			}
		})
	}
}

// TestLinuxProcMemReader tests the real Linux /proc-based reader (if running on Linux)
func TestLinuxProcMemReader(t *testing.T) {
	initLogger()

	// Skip on non-Linux systems
	if runtime.GOOS != "linux" {
		t.Skipf("Test only runs on Linux (GOOS=%s)", runtime.GOOS)
		return
	}

	// Test with the current process
	reader := &LinuxProcMemReader{}

	// Get our own RSS
	rss, err := reader.GetPIDRSSBytes(os.Getpid())
	assert.NoError(t, err, "Should be able to read RSS")
	assert.Greater(t, rss, int64(0), "RSS should be > 0")
	assert.Less(t, rss, int64(10*1024*1024*1024), "RSS should be < 10GB for test process")

	// Get total memory
	total, err := reader.GetMemTotalBytes()
	assert.NoError(t, err, "Should be able to read total memory")
	assert.Greater(t, total, int64(0), "Total memory should be > 0")
	assert.Less(t, rss, total, "Process RSS should be less than total memory")
}

// TestMonitorProcessesMemLimitsIntegration tests that monitorProcesses emits memory metrics when MemLimits configured
func TestMonitorProcessesMemLimitsIntegration(t *testing.T) {
	initLogger()

	// Create config with MemLimits enabled
	cfg := &config.Config{
		MemLimits: &config.MemLimits{
			Enabled:         true,
			CandidateCmds:   "sync|edit",
			ReCandidateCmds: regexp.MustCompile("sync|edit"),
			Groups: []config.MemLimitGroup{
				{
					Description:         "standard_group",
					Users:               ".*",
					ReUsers:             regexp.MustCompile(".*"),
					CmdMaxPercentageInt: 10,
				},
			},
		},
	}

	env := map[string]string{}
	p4m := newP4MonitorMetrics(cfg, &env, tlogger)

	// Mock memory reader
	p4m.memReader = &FakeMemReader{
		RSSByPid: map[int]int64{
			1000: 50 * 1024 * 1024, // sync: 5%
			1001: 80 * 1024 * 1024, // edit: 8%
			1002: 30 * 1024 * 1024, // fstat (blocked): included in active memory only
		},
		TotalMemory: 1000 * 1024 * 1024,
	}

	// Simulate monitor show output with parsed processes
	monitorOutput := []string{
		"1000|test-program|R|alice|00:00:05|sync",
		"1001|test-program|R|bob|00:00:10|edit",
		"1002|test-program|B|carol|00:00:20|fstat",
	}

	// Parse monitor output
	result := p4m.parseMonitorShow(monitorOutput)

	// Call evaluateMemLimits
	eval, err := evaluateMemLimits(result.processes, p4m.config.MemLimits, p4m.memReader, p4m.logger)
	assert.NoError(t, err)
	assert.NotNil(t, eval)

	// Verify memory percentages are calculated
	assert.Equal(t, 2, len(eval.MemoryPctByCmd), "should have 2 commands")
	assert.Equal(t, 2, len(eval.MemoryPctByUser), "should have 2 users")
	assert.Equal(t, 3, len(eval.ActiveMemoryByCmd), "should include blocked command for active memory")
	assert.Equal(t, 3, len(eval.ActiveMemoryByUser), "should include blocked user for active memory")

	// Check that metrics are within expected range
	syncPct := eval.MemoryPctByCmd["sync"]
	editPct := eval.MemoryPctByCmd["edit"]
	assert.Greater(t, syncPct, 4.0)
	assert.Less(t, syncPct, 6.0)
	assert.Greater(t, editPct, 7.0)
	assert.Less(t, editPct, 9.0)

	// Verify per-user metrics
	alicePct := eval.MemoryPctByUser["alice"]
	bobPct := eval.MemoryPctByUser["bob"]
	assert.Greater(t, alicePct, 4.0)
	assert.Less(t, alicePct, 6.0)
	assert.Greater(t, bobPct, 7.0)
	assert.Less(t, bobPct, 9.0)

	// Verify active memory maps include all states, including blocked
	assert.Equal(t, int64(50*1024*1024), eval.ActiveMemoryByCmd["sync"])
	assert.Equal(t, int64(80*1024*1024), eval.ActiveMemoryByCmd["edit"])
	assert.Equal(t, int64(30*1024*1024), eval.ActiveMemoryByCmd["fstat"])
	assert.Equal(t, int64(50*1024*1024), eval.ActiveMemoryByUser["alice"])
	assert.Equal(t, int64(80*1024*1024), eval.ActiveMemoryByUser["bob"])
	assert.Equal(t, int64(30*1024*1024), eval.ActiveMemoryByUser["carol"])

	// Verify no kill candidates (under limits)
	assert.Equal(t, 0, len(eval.KillCandidates))
}

// TestMonitorProcessesMemLimitsWithKillCandidates tests that kill candidates are tracked
func TestMonitorProcessesMemLimitsWithKillCandidates(t *testing.T) {
	initLogger()

	// Create config with strict MemLimits
	cfg := &config.Config{
		MemLimits: &config.MemLimits{
			Enabled:         true,
			CandidateCmds:   ".*",
			ReCandidateCmds: regexp.MustCompile(".*"),
			Groups: []config.MemLimitGroup{
				{
					Description:         "strict_group",
					Users:               ".*",
					ReUsers:             regexp.MustCompile(".*"),
					CmdMaxPercentageInt: 5, // 5% limit - strict
				},
			},
		},
	}

	env := map[string]string{}
	p4m := newP4MonitorMetrics(cfg, &env, tlogger)

	// Mock memory reader with high memory usage
	p4m.memReader = &FakeMemReader{
		RSSByPid: map[int]int64{
			1000: 100 * 1024 * 1024, // 10% - exceeds 5% limit
			1001: 50 * 1024 * 1024,  // 5% - exactly at limit
		},
		TotalMemory: 1000 * 1024 * 1024,
	}

	// Simulate monitor show output
	monitorOutput := []string{
		"1000|test-program|R|alice|00:00:05|sync",
		"1001|test-program|R|bob|00:00:10|edit",
	}

	// Parse and evaluate
	result := p4m.parseMonitorShow(monitorOutput)
	eval, err := evaluateMemLimits(result.processes, p4m.config.MemLimits, p4m.memReader, p4m.logger)
	assert.NoError(t, err)
	assert.NotNil(t, eval)

	// Should have 1 kill candidate (sync from alice at 10%)
	assert.Equal(t, 1, len(eval.KillCandidates))
	assert.Equal(t, 1000, eval.KillCandidates[0].Pid)
	assert.Equal(t, "alice", eval.KillCandidates[0].User)
	assert.Equal(t, "sync", eval.KillCandidates[0].Cmd)
	assert.Equal(t, "cmd_max_percentage", eval.KillCandidates[0].ReasonType)
}

// FakeTerminator is a mock implementation of ProcessTerminator for testing
type FakeTerminator struct {
	TerminatedPIDs []int // PIDs that were terminated
	ShouldFail     bool  // If true, return error for all terminate calls
	DryRunMode     bool  // Track if operating in dry-run mode
}

func (f *FakeTerminator) TerminateProcess(pid int, user, cmd string) (bool, error) {
	if f.ShouldFail {
		return false, fmt.Errorf("simulated termination failure for PID %d", pid)
	}
	f.TerminatedPIDs = append(f.TerminatedPIDs, pid)
	return true, nil
}

// TestTerminateMemLimitViolators tests the termination logic
func TestTerminateMemLimitViolators(t *testing.T) {
	initLogger()

	cfg := &config.Config{
		MemLimits: &config.MemLimits{
			Enabled:         true,
			EnforceKills:    true,
			ReCandidateCmds: regexp.MustCompile(".*"),
			Groups: []config.MemLimitGroup{
				{
					Description:         "test_group",
					Users:               ".*",
					ReUsers:             regexp.MustCompile(".*"),
					CmdMaxPercentageInt: 5,
				},
			},
		},
	}

	env := map[string]string{}
	p4m := newP4MonitorMetrics(cfg, &env, tlogger)

	// Create evaluation with kill candidates
	eval := &MemLimitEvaluation{
		MemoryPctByCmd:  make(map[string]float64),
		MemoryPctByUser: make(map[string]float64),
		KillCandidates: []KillAction{
			{Pid: 100, User: "alice", Cmd: "sync", RSSBytes: 100 * 1024 * 1024, MemPercentage: 10.0, ReasonType: "cmd_max_percentage", MatchedGroup: "test_group", ThresholdValue: "5%"},
			{Pid: 101, User: "bob", Cmd: "edit", RSSBytes: 80 * 1024 * 1024, MemPercentage: 8.0, ReasonType: "cmd_max_percentage", MatchedGroup: "test_group", ThresholdValue: "5%"},
		},
	}

	// Test with FakeTerminator
	terminator := &FakeTerminator{}
	killed := p4m.terminateMemLimitViolators(eval, terminator)

	assert.Equal(t, 2, killed, "should have killed 2 processes")
	assert.Equal(t, 2, p4m.memlimitKillCount, "kill counter should be incremented")
	assert.Equal(t, []int{100, 101}, terminator.TerminatedPIDs, "correct PIDs should be terminated")
}

// TestTerminateMemLimitViolatorsWithFailure tests termination failure handling
func TestTerminateMemLimitViolatorsWithFailure(t *testing.T) {
	initLogger()

	cfg := &config.Config{
		MemLimits: &config.MemLimits{
			Enabled:         true,
			EnforceKills:    true,
			ReCandidateCmds: regexp.MustCompile(".*"),
			Groups: []config.MemLimitGroup{
				{
					Description:         "test_group",
					Users:               ".*",
					ReUsers:             regexp.MustCompile(".*"),
					CmdMaxPercentageInt: 5,
				},
			},
		},
	}

	env := map[string]string{}
	p4m := newP4MonitorMetrics(cfg, &env, tlogger)

	// Create evaluation with kill candidates
	eval := &MemLimitEvaluation{
		MemoryPctByCmd:  make(map[string]float64),
		MemoryPctByUser: make(map[string]float64),
		KillCandidates: []KillAction{
			{Pid: 100, User: "alice", Cmd: "sync", RSSBytes: 100 * 1024 * 1024, MemPercentage: 10.0, ReasonType: "cmd_max_percentage", MatchedGroup: "test_group", ThresholdValue: "5%"},
			{Pid: 101, User: "bob", Cmd: "edit", RSSBytes: 80 * 1024 * 1024, MemPercentage: 8.0, ReasonType: "cmd_max_percentage", MatchedGroup: "test_group", ThresholdValue: "5%"},
		},
	}

	// Test with failing FakeTerminator
	terminator := &FakeTerminator{ShouldFail: true}
	killed := p4m.terminateMemLimitViolators(eval, terminator)

	assert.Equal(t, 0, killed, "should have killed 0 processes when terminator fails")
	assert.Equal(t, 0, p4m.memlimitKillCount, "kill counter should remain 0 on failure")
}

// TestTerminateMemLimitViolatorsEmpty tests with no kill candidates
func TestTerminateMemLimitViolatorsEmpty(t *testing.T) {
	initLogger()

	cfg := &config.Config{}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(cfg, &env, tlogger)

	eval := &MemLimitEvaluation{
		MemoryPctByCmd:  make(map[string]float64),
		MemoryPctByUser: make(map[string]float64),
		KillCandidates:  []KillAction{},
	}

	terminator := &FakeTerminator{}
	killed := p4m.terminateMemLimitViolators(eval, terminator)

	assert.Equal(t, 0, killed, "should kill no processes when none are candidates")
	assert.Equal(t, 0, len(terminator.TerminatedPIDs), "terminator should not be called")
}

// TestP4ProcessTerminatorDryRun tests dry-run mode
func TestP4ProcessTerminatorDryRun(t *testing.T) {
	initLogger()

	cfg := &config.Config{}
	env := map[string]string{}
	p4m := newP4MonitorMetrics(cfg, &env, tlogger)
	p4m.dryrun = true // Set dry-run mode

	terminator := &P4ProcessTerminator{
		p4m:    p4m,
		logger: tlogger,
	}

	// In dry-run mode, should not fail and should not actually execute
	success, err := terminator.TerminateProcess(999, "testuser", "testtcmd")
	assert.NoError(t, err, "dry-run should not error")
	assert.True(t, success, "dry-run should return success")
}

// TestMemLimitsIntegrationWithEnforcement tests full flow from evaluation to termination
func TestMemLimitsIntegrationWithEnforcement(t *testing.T) {
	initLogger()

	cfg := &config.Config{
		MemLimits: &config.MemLimits{
			Enabled:         true,
			EnforceKills:    true,
			CandidateCmds:   ".*",
			ReCandidateCmds: regexp.MustCompile(".*"),
			Groups: []config.MemLimitGroup{
				{
					Description:         "strict_group",
					Users:               ".*",
					ReUsers:             regexp.MustCompile(".*"),
					CmdMaxPercentageInt: 5,
				},
			},
		},
	}

	env := map[string]string{}
	p4m := newP4MonitorMetrics(cfg, &env, tlogger)

	// Replace terminator with fake for testing
	fakeTerminator := &FakeTerminator{}
	p4m.terminator = fakeTerminator

	// Simulate monitor output with high memory usage
	monitorOutput := []string{
		"1000|test-program|R|alice|00:00:05|sync",
		"1001|test-program|R|bob|00:00:10|edit",
	}

	// Parse monitor output
	result := p4m.parseMonitorShow(monitorOutput)

	// Mock memory reader with high usage
	fakeMemReader := &FakeMemReader{
		RSSByPid: map[int]int64{
			1000: 100 * 1024 * 1024, // 10% - exceeds 5% limit
			1001: 80 * 1024 * 1024,  // 8% - exceeds 5% limit
		},
		TotalMemory: 1000 * 1024 * 1024,
	}
	p4m.memReader = fakeMemReader

	// Evaluate memory limits
	eval, err := evaluateMemLimits(result.processes, p4m.config.MemLimits, p4m.memReader, p4m.logger)
	assert.NoError(t, err)
	assert.NotNil(t, eval)
	assert.Equal(t, 2, len(eval.KillCandidates), "should have 2 kill candidates")

	// Terminate violators
	killed := p4m.terminateMemLimitViolators(eval, p4m.terminator)
	assert.Equal(t, 2, killed, "should have killed 2 processes")
	assert.Equal(t, 2, p4m.memlimitKillCount, "kill counter should be 2")
	assert.Equal(t, []int{1000, 1001}, fakeTerminator.TerminatedPIDs, "correct PIDs terminated")
}
