package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

func scratchFixture(t *testing.T, base string) (string, *os.File) {
	t.Helper()
	path, lease, _, err := updateStart(base, "scratch", "-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { lease.Close() })
	return path, lease
}

func scratchFinish(t *testing.T, base, path string) error {
	t.Helper()
	_, gate, err := updateGate(base)
	if err != nil {
		t.Fatal(err)
	}
	defer gate.Close()
	return updateScratchFinish(path)
}

func scratchKinds(entries []updateEntry) map[string]string {
	kinds := map[string]string{}
	for _, entry := range entries {
		kinds[entry.Path] = entry.Kind
	}
	return kinds
}

func TestScratchTransactionLayoutAndKinds(t *testing.T) {
	base := physicalTempDir(t)
	scratch, _ := scratchFixture(t, base)
	candidate, _ := updateFixture(t, base, 0, 10)
	if !strings.HasPrefix(filepath.Base(scratch), "scratch.") {
		t.Fatalf("scratch allocated as %s", scratch)
	}
	for _, directory := range []string{"control", "runs"} {
		st, err := os.Lstat(filepath.Join(scratch, directory))
		if err != nil || !st.IsDir() || st.Mode().Perm() != 0700 {
			t.Fatalf("scratch %s is not private: %v %v", directory, st, err)
		}
	}
	for _, directory := range []string{"control", "runs"} {
		if _, err := os.Lstat(filepath.Join(candidate, directory)); !os.IsNotExist(err) {
			t.Fatalf("candidate layout changed: %s %v", directory, err)
		}
	}
	entries, removed, err := updateCollect(base, true, true, time.Now().Add(48*time.Hour), 0)
	kinds := scratchKinds(entries)
	if err != nil || len(removed) != 0 || len(entries) != 2 || kinds[scratch] != "scratch" || kinds[candidate] != "candidate" {
		t.Fatalf("held transactions: %+v %v %v", entries, removed, err)
	}
	for _, entry := range entries {
		if !entry.Active || entry.Eligible {
			t.Fatalf("held lease is collectible: %+v", entry)
		}
	}
	out, err := exec.Command(os.Args[0], "update-cache", "status", base).Output()
	if err != nil {
		t.Fatal(err)
	}
	var report struct {
		Transactions []map[string]any `json:"transactions"`
	}
	if err = json.Unmarshal(out, &report); err != nil || len(report.Transactions) != 2 {
		t.Fatalf("%s %v", out, err)
	}
	for _, entry := range report.Transactions {
		if want := map[string]string{scratch: "scratch", candidate: "candidate"}[entry["path"].(string)]; entry["kind"] != want {
			t.Fatalf("status kind: %s", out)
		}
	}
}

func TestScratchTransactionRetention(t *testing.T) {
	base := physicalTempDir(t)
	empty, lease := scratchFixture(t, base)
	if err := scratchFinish(t, base, empty); err != nil {
		t.Fatal(err)
	}
	if r, err := updateRead(empty); err != nil || !r.Complete {
		t.Fatalf("empty scratch transaction incomplete: %+v %v", r, err)
	}
	if _, removed, err := updateCollect(base, true, false, time.Now(), updateLimit); err != nil || len(removed) != 0 {
		t.Fatalf("collected under lease: %v %v", removed, err)
	}
	lease.Close()
	retained, lease := scratchFixture(t, base)
	if err := os.Mkdir(filepath.Join(retained, "runs/run"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(retained, "control/entry-environment"), []byte("SECRET=1\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := scratchFinish(t, base, retained); err != nil {
		t.Fatal(err)
	}
	lease.Close()
	if r, err := updateRead(retained); err != nil || r.Complete {
		t.Fatalf("retained run completed its transaction: %+v %v", r, err)
	}
	if _, err := os.Lstat(filepath.Join(retained, "control/entry-environment")); !os.IsNotExist(err) {
		t.Fatalf("entry environment retained: %v", err)
	}
	_, removed, err := updateCollect(base, true, false, time.Now(), updateLimit)
	if err != nil || len(removed) != 1 || removed[0] != empty {
		t.Fatalf("immediate collection: %v %v", removed, err)
	}
	entries, removed, err := updateCollect(base, false, false, time.Now(), 0)
	if err != nil || len(removed) != 0 || len(entries) != 1 || !entries[0].Eligible || entries[0].Kind != "scratch" {
		t.Fatalf("budget: %+v %v", entries, err)
	}
	_, removed, err = updateCollect(base, true, false, time.Now().Add(25*time.Hour), updateLimit)
	if err != nil || len(removed) != 1 || removed[0] != retained {
		t.Fatalf("expiry: %v %v", removed, err)
	}
}

func TestScratchAndCandidatesShareBudget(t *testing.T) {
	base := physicalTempDir(t)
	candidate, lease := updateFixture(t, base, 2*time.Hour, 7<<30)
	lease.Close()
	scratch, lease := scratchFixture(t, base)
	r, err := updateRead(scratch)
	if err != nil {
		t.Fatal(err)
	}
	r.Touched = time.Now().Add(-time.Hour)
	if err = atomic(filepath.Join(scratch, ".transaction.json"), r); err != nil {
		t.Fatal(err)
	}
	f, err := os.Create(filepath.Join(scratch, "payload"))
	if err != nil {
		t.Fatal(err)
	}
	if err = f.Truncate(7 << 30); err != nil {
		t.Fatal(err)
	}
	f.Close()
	lease.Close()
	_, removed, err := updateCollect(base, true, false, time.Now(), updateLimit)
	if err != nil || len(removed) != 1 || removed[0] != candidate {
		t.Fatalf("shared budget: %v %v", removed, err)
	}
	if _, err = os.Stat(scratch); err != nil {
		t.Fatal(err)
	}
}

func TestScratchTransactionsDoNotResume(t *testing.T) {
	base := physicalTempDir(t)
	scratch, lease := scratchFixture(t, base)
	lease.Close()
	for _, kind := range []string{"candidate", "scratch"} {
		if _, admitted, _, err := updateStart(base, kind, scratch); err == nil {
			admitted.Close()
			t.Fatalf("%s resume adopted a scratch transaction", kind)
		}
	}
	if _, admitted, _, err := updateStart(base, "other", "-"); err == nil {
		admitted.Close()
		t.Fatal("unknown transaction kind accepted")
	}
}

func TestScratchEngineRegistrationWitnessesContainers(t *testing.T) {
	base := physicalTempDir(t)
	scratch, lease := scratchFixture(t, base)
	engine := filepath.Join(t.TempDir(), "docker")
	if err := os.WriteFile(engine, []byte("#!/bin/sh\nif [ \"$1\" = info ]; then echo daemon; else echo running-container; fi\n"), 0700); err != nil {
		t.Fatal(err)
	}
	if got := updateCacheAction([]string{"engine", base, scratch, engine}); got != 0 {
		t.Fatalf("registration: %d", got)
	}
	r, err := updateRead(scratch)
	if err != nil || !slices.Equal(r.Engines, []string{engine}) || r.EngineIdentities[engine] != "daemon" {
		t.Fatalf("scratch engine not recorded: %+v %v", r, err)
	}
	if err = scratchFinish(t, base, scratch); err != nil {
		t.Fatal(err)
	}
	lease.Close()
	entries, removed, err := updateCollect(base, true, true, time.Now(), 0)
	if err != nil || len(removed) != 0 || len(entries) != 1 || !entries[0].Active {
		t.Fatalf("scratch container witness ignored: %+v %v %v", entries, removed, err)
	}
}

func TestScratchFinishDoesNotFollowLinks(t *testing.T) {
	base := physicalTempDir(t)
	scratch, _ := scratchFixture(t, base)
	outside := t.TempDir()
	secret := filepath.Join(outside, "entry-environment")
	if err := os.WriteFile(secret, []byte("unrelated\n"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, directory := range []string{"control", "runs"} {
		if err := os.Remove(filepath.Join(scratch, directory)); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(outside, filepath.Join(scratch, directory)); err != nil {
			t.Fatal(err)
		}
	}
	if err := scratchFinish(t, base, scratch); err == nil {
		t.Fatal("linked scratch layout accepted")
	}
	if _, err := os.Stat(secret); err != nil {
		t.Fatalf("removed a file through a link: %v", err)
	}
	if r, err := updateRead(scratch); err != nil || r.Complete {
		t.Fatalf("unverifiable runs completed the transaction: %+v %v", r, err)
	}
}

type scratchReport struct {
	Environment []string `json:"environment"`
	Descriptors []string `json:"descriptors"`
	Lease       string   `json:"lease"`
	Group       int      `json:"group"`
}

func scratchIdentity(st *syscall.Stat_t) string { return fmt.Sprintf("%d:%d", st.Dev, st.Ino) }

// Re-executed as a scratch workload; reports the context it actually received.
func TestScratchProcessHelper(t *testing.T) {
	path := os.Getenv("CHAINMAN_TEST_SCRATCH_REPORT")
	if path == "" {
		return
	}
	report := scratchReport{Environment: os.Environ(), Group: syscall.Getpgrp()}
	directory, err := os.Open("/dev/fd")
	if err != nil {
		t.Fatal(err)
	}
	names, err := directory.Readdirnames(-1)
	directory.Close()
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range names {
		var st syscall.Stat_t
		if fd, err := strconv.Atoi(name); err == nil && fd >= 3 && syscall.Fstat(fd, &st) == nil {
			report.Descriptors = append(report.Descriptors, scratchIdentity(&st))
		}
	}
	if transaction := os.Getenv("CHAINMAN_SCRATCH_TRANSACTION"); transaction != "" {
		var st syscall.Stat_t
		if err = syscall.Stat(filepath.Join(transaction, ".lease"), &st); err != nil {
			t.Fatal(err)
		}
		report.Lease = scratchIdentity(&st)
	}
	if err = atomic(path, report); err != nil {
		t.Fatal(err)
	}
}

func readScratchReport(t *testing.T, path string) scratchReport {
	t.Helper()
	var report scratchReport
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(data, &report); err != nil {
		t.Fatal(err)
	}
	return report
}

func scratchSupervisor(t *testing.T, base string, argv ...string) *exec.Cmd {
	t.Helper()
	cmd := exec.Command(os.Args[0], append([]string{"update-cache", "scratch", base}, argv...)...)
	for _, entry := range os.Environ() {
		if !strings.HasPrefix(entry, "CHAINMAN_") && !strings.HasPrefix(entry, "TOOLCHAIN_") {
			cmd.Env = append(cmd.Env, entry)
		}
	}
	// A nested supervisor replaces, never repeats, its caller's transaction.
	cmd.Env = append(cmd.Env, "CHAINMAN_SCRATCH_TRANSACTION=/stale-transaction")
	return cmd
}

func TestScratchSupervisorStatusAndRetention(t *testing.T) {
	for _, test := range []struct {
		name, script string
		want         int
		retained     bool
	}{
		{"success", `test -d "$CHAINMAN_SCRATCH_TRANSACTION/runs" && test -d "$CHAINMAN_SCRATCH_TRANSACTION/control"`, 0, false},
		{"failure", "exit 3", 3, false},
		{"signal", "kill -KILL $$", 128 + int(syscall.SIGKILL), false},
		{"retained", `mkdir "$CHAINMAN_SCRATCH_TRANSACTION/runs/run" && printf 'SECRET=1\n' > "$CHAINMAN_SCRATCH_TRANSACTION/control/entry-environment" && exit 5`, 5, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			base := physicalTempDir(t)
			out, err := scratchSupervisor(t, base, "/bin/sh", "-c", test.script).CombinedOutput()
			if got := exitCode(err); got != test.want {
				t.Fatalf("exit %d: %s", got, out)
			}
			paths, _ := filepath.Glob(filepath.Join(base, "v1/scratch.*"))
			if (len(paths) == 1) != test.retained || len(paths) > 1 {
				t.Fatalf("retention %v: %s", paths, out)
			}
			if !test.retained {
				return
			}
			if _, err = os.Lstat(filepath.Join(paths[0], "control/entry-environment")); !os.IsNotExist(err) {
				t.Fatalf("entry environment retained: %v", err)
			}
			if _, err = os.Stat(filepath.Join(paths[0], "runs/run")); err != nil {
				t.Fatal(err)
			}
			entries, _, err := updateCollect(base, false, false, time.Now(), updateLimit)
			if err != nil || len(entries) != 1 || entries[0].Kind != "scratch" || entries[0].Active || entries[0].Eligible || entries[0].receipt.Complete {
				t.Fatalf("retained transaction: %+v %v", entries, err)
			}
		})
	}
}

func TestScratchSupervisorEnvironmentAndLease(t *testing.T) {
	base := physicalTempDir(t)
	path := filepath.Join(physicalTempDir(t), "report.json")
	cmd := scratchSupervisor(t, base, os.Args[0], "-test.run=^TestScratchProcessHelper$")
	cmd.Env = append(cmd.Env, "CHAINMAN_TEST_SCRATCH_REPORT="+path)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("%s %v", out, err)
	}
	report := readScratchReport(t, path)
	transactions := []string{}
	for _, entry := range report.Environment {
		if value, ok := strings.CutPrefix(entry, "CHAINMAN_SCRATCH_TRANSACTION="); ok {
			transactions = append(transactions, value)
		}
	}
	if len(transactions) != 1 || filepath.Dir(transactions[0]) != filepath.Join(base, "v1") || !strings.HasPrefix(filepath.Base(transactions[0]), "scratch.") {
		t.Fatalf("scratch transaction not advertised exactly once: %v", transactions)
	}
	if report.Lease == "" || slices.Contains(report.Descriptors, report.Lease) {
		t.Fatalf("workload inherited the supervisor lease: %+v", report)
	}
	if report.Group != syscall.Getpgrp() {
		t.Fatalf("workload left the caller's process group: %d != %d", report.Group, syscall.Getpgrp())
	}
}

func TestScratchSupervisorRelaysTermination(t *testing.T) {
	for _, test := range []struct {
		signal syscall.Signal
		name   string
		want   int
	}{{syscall.SIGTERM, "TERM", 7}, {syscall.SIGHUP, "HUP", 8}} {
		t.Run(test.name, func(t *testing.T) {
			base, directory := physicalTempDir(t), physicalTempDir(t)
			ready, marker := filepath.Join(directory, "ready"), filepath.Join(directory, "marker")
			script := "trap 'echo TERM > " + quote(marker) + "; exit 7' TERM; trap 'echo HUP > " + quote(marker) + "; exit 8' HUP\n" +
				"echo $$ > " + quote(ready) + ".tmp && mv " + quote(ready) + ".tmp " + quote(ready) + "\nwhile :; do sleep 0.05; done\n"
			cmd := scratchSupervisor(t, base, "/bin/sh", "-c", script)
			// A file, unlike a pipe, never makes Wait depend on the workload.
			output, err := os.Create(filepath.Join(directory, "output"))
			if err != nil {
				t.Fatal(err)
			}
			defer output.Close()
			cmd.Stdout, cmd.Stderr = output, output
			log := func() string { data, _ := os.ReadFile(output.Name()); return string(data) }
			if err = cmd.Start(); err != nil {
				t.Fatal(err)
			}
			done := make(chan error, 1)
			go func() { done <- cmd.Wait() }()
			var result error
			exited := false
			wait := func(timeout time.Duration) bool {
				select {
				case result = <-done:
					exited = true
				case <-time.After(timeout):
				}
				return exited
			}
			t.Cleanup(func() {
				if data, err := os.ReadFile(ready); err == nil {
					if pid, err := strconv.Atoi(strings.TrimSpace(string(data))); err == nil {
						syscall.Kill(pid, syscall.SIGKILL)
					}
				}
				if !exited {
					cmd.Process.Kill()
					<-done
				}
			})
			for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(10 * time.Millisecond) {
				if _, err = os.Stat(ready); err == nil {
					break
				}
				if time.Now().After(deadline) || wait(0) {
					t.Fatalf("workload did not start: %v %s", result, log())
				}
			}
			// The terminal interrupts the workload's group itself. A direct
			// interrupt of the supervisor must not end it or release the lease.
			if err = cmd.Process.Signal(syscall.SIGINT); err != nil {
				t.Fatal(err)
			}
			if wait(200 * time.Millisecond) {
				t.Fatalf("supervisor ended on SIGINT: %v %s", result, log())
			}
			if _, err = os.Stat(marker); !os.IsNotExist(err) {
				t.Fatal("SIGINT was relayed to the workload")
			}
			if err = cmd.Process.Signal(test.signal); err != nil {
				t.Fatal(err)
			}
			if !wait(10 * time.Second) {
				t.Fatal("termination was not relayed")
			}
			if exitCode(result) != test.want {
				t.Fatalf("termination status %v: %s", result, log())
			}
			if data, err := os.ReadFile(marker); err != nil || strings.TrimSpace(string(data)) != test.name {
				t.Fatalf("workload received %q, %v", data, err)
			}
		})
	}
}

func scratchRunFixture(t *testing.T, command any) string {
	t.Helper()
	base := physicalTempDir(t)
	scratch, _ := scratchFixture(t, base)
	run := filepath.Join(scratch, "runs", "run")
	if err := os.Mkdir(run, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(run, "copy"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := atomic(filepath.Join(run, "command.json"), command); err != nil {
		t.Fatal(err)
	}
	return run
}

func scratchExecCommand(t *testing.T, run string, files ...*os.File) (int, string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, os.Args[0], "scratch-exec", run)
	cmd.WaitDelay = time.Second
	cmd.Env = append(os.Environ(), "SCRATCH_INHERITED=1", "CHAINMAN_UPDATE_LEASE_FD=3")
	cmd.ExtraFiles = files
	var output bytes.Buffer
	cmd.Stdout, cmd.Stderr = &output, &output
	err := cmd.Run()
	if ctx.Err() != nil {
		t.Fatalf("scratch-exec did not finish: %s", output.String())
	}
	return exitCode(err), output.String()
}

func scratchRetained(t *testing.T, run string) int {
	t.Helper()
	var retained struct {
		Status *int `json:"status"`
	}
	if err := readJSON(filepath.Join(run, "retained"), &retained); err != nil || retained.Status == nil {
		t.Fatalf("missing retention receipt: %v", err)
	}
	if _, err := os.Stat(filepath.Join(run, "copy")); err != nil {
		t.Fatal(err)
	}
	return *retained.Status
}

func TestScratchExecOutcomes(t *testing.T) {
	directory := physicalTempDir(t)
	tools := physicalTempDir(t)
	output := filepath.Join(directory, "output")
	// Resolve argv[0] through the declared PATH, not the caller's.
	if err := os.WriteFile(filepath.Join(tools, "scratch-probe"), []byte("#!/bin/sh\npwd > "+quote(output)+"\nexit \"${SCRATCH_STATUS:-0}\"\n"), 0700); err != nil {
		t.Fatal(err)
	}
	path := tools + ":/bin:/usr/bin"
	for _, test := range []struct {
		name   string
		status string
		keep   bool
		want   int
	}{
		{"success", "0", false, 0},
		{"failure", "5", false, 5},
		{"kept", "0", true, 0},
	} {
		t.Run(test.name, func(t *testing.T) {
			os.Remove(output)
			run := scratchRunFixture(t, map[string]any{
				"argv": []string{"scratch-probe"}, "directory": directory, "keep": test.keep,
				"environment": map[string]string{"PATH": path, "SCRATCH_STATUS": test.status},
			})
			got, out := scratchExecCommand(t, run)
			if got != test.want {
				t.Fatalf("exit %d: %s", got, out)
			}
			if data, err := os.ReadFile(output); err != nil || strings.TrimSpace(string(data)) != directory {
				t.Fatalf("workload directory %q %v: %s", data, err, out)
			}
			switch test.name {
			case "success":
				if _, err := os.Lstat(run); !os.IsNotExist(err) || strings.Contains(out, "scratch copy") {
					t.Fatalf("successful run retained: %v %s", err, out)
				}
			case "failure":
				if status := scratchRetained(t, run); status != 5 || !strings.Contains(out, "Chainman: scratch copy retained at "+run+"/copy (exit 5); disposable, not a backup. Retention: up to 24 hours / 12 GiB across idle transactions.\n") {
					t.Fatalf("failure retention %d: %s", status, out)
				}
			case "kept":
				if status := scratchRetained(t, run); status != 0 || !strings.Contains(out, "Chainman: scratch copy kept at "+run+"/copy; disposable, not a backup.") || strings.Contains(out, "(exit") {
					t.Fatalf("kept run %d: %s", status, out)
				}
			}
		})
	}
}

func TestScratchExecEnvironmentAndDescriptors(t *testing.T) {
	directory := physicalTempDir(t)
	path := filepath.Join(directory, "report.json")
	inherited, err := os.OpenFile(filepath.Join(directory, "inherited"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		t.Fatal(err)
	}
	defer inherited.Close()
	environment := map[string]string{
		"CHAINMAN_TEST_SCRATCH_REPORT": path, "PATH": "/bin:/usr/bin",
		"SCRATCH_LITERAL": "spaces $() = and 'quotes'", "SCRATCH_EMPTY": "",
	}
	// Stale descriptor advertisements must not resurrect the inherited file.
	declared := map[string]string{"TOOLCHAIN_LOCK_FD": "3", "CHAINMAN_SERVICE_LEASE_FDS": "[3]", "CHAINMAN_UPDATE_LEASE_FD": "3"}
	for name, value := range environment {
		declared[name] = value
	}
	run := scratchRunFixture(t, map[string]any{
		"argv": []string{os.Args[0], "-test.run=^TestScratchProcessHelper$"}, "directory": directory, "environment": declared,
	})
	if got, out := scratchExecCommand(t, run, inherited); got != 0 {
		t.Fatalf("exit %d: %s", got, out)
	}
	report := readScratchReport(t, path)
	want := []string{"CHAINMAN_STORAGE_FDS=[]"} // The task boundary's own, empty, lease list.
	for name, value := range environment {
		want = append(want, name+"="+value)
	}
	slices.Sort(want)
	slices.Sort(report.Environment)
	if !slices.Equal(report.Environment, want) {
		t.Fatalf("workload environment:\n%q\nwant:\n%q", report.Environment, want)
	}
	st, err := inherited.Stat()
	if err != nil {
		t.Fatal(err)
	}
	if slices.Contains(report.Descriptors, scratchIdentity(st.Sys().(*syscall.Stat_t))) {
		t.Fatalf("workload inherited a caller descriptor: %+v", report)
	}
}

func TestScratchExecOwnerLossCancels(t *testing.T) {
	directory := physicalTempDir(t)
	ready := filepath.Join(directory, "ready")
	run := scratchRunFixture(t, map[string]any{
		"argv": []string{"/bin/sh", "-c", ": > " + quote(ready) + "; exec sleep 300"}, "directory": directory,
		"environment": map[string]string{"PATH": "/bin:/usr/bin"}, "owner_fd": 3, "shutdown_seconds": 2,
	})
	reader, writer, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	// Losing the caller closes its write end, as SIGKILL of the caller would.
	closed := make(chan struct{})
	defer func() { <-closed }()
	go func() {
		defer close(closed)
		for deadline := time.Now().Add(30 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
			if _, err := os.Stat(ready); err == nil {
				break
			}
		}
		writer.Close()
	}()
	started := time.Now()
	got, out := scratchExecCommand(t, run, reader)
	reader.Close()
	if got < 128 || time.Since(started) > 30*time.Second {
		t.Fatalf("owner loss did not cancel: %d %s", got, out)
	}
	if _, err = os.Stat(ready); err != nil {
		t.Fatalf("workload never started: %s", out)
	}
	if status := scratchRetained(t, run); status != got {
		t.Fatalf("retained status %d != %d", status, got)
	}
}

func TestScratchExecRefusesUnsafeRuns(t *testing.T) {
	directory := physicalTempDir(t)
	valid := map[string]any{"argv": []string{"/bin/sh", "-c", "exit 0"}, "directory": directory}
	for _, test := range []struct {
		name  string
		setup func(t *testing.T) string
	}{
		{"relative", func(t *testing.T) string { return "runs/run" }},
		{"unnormalized", func(t *testing.T) string { return scratchRunFixture(t, valid) + "/../run" }},
		{"wrong parent", func(t *testing.T) string {
			run := filepath.Join(filepath.Dir(filepath.Dir(scratchRunFixture(t, valid))), "control", "run")
			if err := os.Mkdir(run, 0700); err != nil {
				t.Fatal(err)
			}
			return run
		}},
		{"candidate", func(t *testing.T) string {
			candidate, _ := updateFixture(t, physicalTempDir(t), 0, 10)
			run := filepath.Join(candidate, "runs", "run")
			if err := os.MkdirAll(run, 0700); err != nil {
				t.Fatal(err)
			}
			return run
		}},
		{"no receipt", func(t *testing.T) string {
			run := filepath.Join(physicalTempDir(t), "v1", "scratch.fake", "runs", "run")
			if err := os.MkdirAll(run, 0700); err != nil {
				t.Fatal(err)
			}
			return run
		}},
		{"public", func(t *testing.T) string {
			run := scratchRunFixture(t, valid)
			if err := os.Chmod(run, 0755); err != nil {
				t.Fatal(err)
			}
			return run
		}},
		{"link", func(t *testing.T) string {
			run := scratchRunFixture(t, valid)
			link := filepath.Join(filepath.Dir(run), "link")
			if err := os.Symlink(run, link); err != nil {
				t.Fatal(err)
			}
			return link
		}},
		{"foreign", func(t *testing.T) string {
			if os.Geteuid() != 0 {
				t.Skip("foreign ownership needs root; ordinary runs validate owned paths")
			}
			run := scratchRunFixture(t, valid)
			if err := os.Chown(run, 12345, 12345); err != nil {
				t.Fatal(err)
			}
			return run
		}},
		{"empty argv", func(t *testing.T) string {
			return scratchRunFixture(t, map[string]any{"argv": []string{}, "directory": directory})
		}},
		{"relative directory", func(t *testing.T) string {
			return scratchRunFixture(t, map[string]any{"argv": []string{"/bin/true"}, "directory": "relative"})
		}},
		{"environment name", func(t *testing.T) string {
			return scratchRunFixture(t, map[string]any{"argv": []string{"/bin/true"}, "directory": directory, "environment": map[string]string{"A=B": "c"}})
		}},
		{"environment value", func(t *testing.T) string {
			return scratchRunFixture(t, map[string]any{"argv": []string{"/bin/true"}, "directory": directory, "environment": map[string]string{"A": "b\x00c"}})
		}},
		{"unknown field", func(t *testing.T) string {
			return scratchRunFixture(t, map[string]any{"argv": []string{"/bin/true"}, "directory": directory, "detached": true})
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			run := test.setup(t)
			got, out := scratchExecCommand(t, run)
			if got != 2 || !strings.Contains(out, "Chainman: scratch-exec:") {
				t.Fatalf("unsafe run accepted: %d %s", got, out)
			}
			if !filepath.IsAbs(run) {
				return
			}
			for _, name := range []string{"task.json", "retained"} {
				if _, err := os.Lstat(filepath.Join(run, name)); !os.IsNotExist(err) {
					t.Fatalf("refused run was modified: %s %v", name, err)
				}
			}
		})
	}
}
