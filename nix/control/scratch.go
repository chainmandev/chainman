package main

// A scratch run executes in a disposable copy below a scratch transaction. Inside
// a container only that transaction is mounted, so this action never needs the
// pool: the transaction's supervisor on the host owns admission and collection.
// Use only receipt helpers that the frozen update-cache fixture also defines.
import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

type scratchCommand struct {
	Argv        []string          `json:"argv"`
	Directory   string            `json:"directory"`
	Environment map[string]string `json:"environment"`
	OwnerFD     int               `json:"owner_fd"`
	Keep        bool              `json:"keep"`
	Shutdown    int               `json:"shutdown_seconds"`
}

func scratchRun(run string) (scratchCommand, error) {
	var c scratchCommand
	if !filepath.IsAbs(run) || filepath.Clean(run) != run || filepath.Base(filepath.Dir(run)) != "runs" {
		return c, fmt.Errorf("scratch run must be an absolute, normalized path in a transaction's runs directory: %s", run)
	}
	transaction := filepath.Dir(filepath.Dir(run))
	if !strings.HasPrefix(filepath.Base(transaction), "scratch.") {
		return c, fmt.Errorf("not a scratch transaction: %s", transaction)
	}
	if _, err := updateRead(transaction); err != nil {
		return c, fmt.Errorf("scratch transaction unavailable: %w", err)
	}
	if err := existingPrivate(run); err != nil {
		return c, err
	}
	if err := readJSON(filepath.Join(run, "command.json"), &c); err != nil {
		return c, fmt.Errorf("scratch command: %w", err)
	}
	if c.Shutdown == 0 {
		c.Shutdown = 10
	}
	if len(c.Argv) == 0 || !filepath.IsAbs(c.Directory) || strings.ContainsRune(c.Directory, 0) || c.Shutdown < 1 || c.Shutdown > 300 {
		return c, fmt.Errorf("invalid scratch command")
	}
	for _, arg := range c.Argv {
		if strings.ContainsRune(arg, 0) {
			return c, fmt.Errorf("NUL in scratch command")
		}
	}
	for name, value := range c.Environment {
		if name == "" || strings.ContainsAny(name, "=\x00") || strings.ContainsRune(value, 0) {
			return c, fmt.Errorf("invalid scratch environment")
		}
	}
	return c, nil
}

func scratchExec(run string) int {
	c, err := scratchRun(run)
	if err != nil {
		fmt.Fprintln(os.Stderr, "Chainman: scratch-exec:", err)
		return 2
	}
	// The run sees exactly its declared environment, and argv[0] resolves
	// through its PATH. No inherited descriptor crosses this boundary, so a
	// descriptor advertisement could only name an unrelated (or absent) file.
	os.Clearenv()
	for name, value := range c.Environment {
		if !descriptorAdvertisement(name) {
			os.Setenv(name, value)
		}
	}
	// The owner pipe stays usable: watchTaskOwner reads it in this process.
	result := exitCode(closeInheritedDescriptors())
	task := filepath.Join(run, "task.json")
	if result == 0 {
		result = exitCode(atomic(task, TaskCommands{Commands: []Command{{Argv: c.Argv, Directory: c.Directory}}, Shutdown: c.Shutdown, OwnerFD: c.OwnerFD}))
	}
	if result == 0 {
		result = taskCommand("command", task)
	}
	if result == 0 && !c.Keep {
		if err = updateRemove(run); err == nil {
			return 0
		}
		fmt.Fprintln(os.Stderr, "Chainman: scratch cleanup:", err)
	}
	if err = atomic(filepath.Join(run, "retained"), struct {
		Status int `json:"status"`
	}{result}); err != nil {
		fmt.Fprintln(os.Stderr, "Chainman: scratch retention receipt:", err)
	}
	state := fmt.Sprintf("retained at %s/copy (exit %d)", run, result)
	if result == 0 && c.Keep {
		state = "kept at " + run + "/copy"
	}
	fmt.Fprintf(os.Stderr, "Chainman: scratch copy %s; disposable, not a backup. Retention: up to 24 hours / 12 GiB across idle transactions.\n", state)
	return result
}
