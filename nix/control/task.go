package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"

	"golang.org/x/sys/unix"
)

type TaskCommands struct {
	Commands      []Command `json:"commands"`
	Timeout       int       `json:"timeout_seconds"`
	Shutdown      int       `json:"shutdown_seconds"`
	RecoveryState string    `json:"recovery_state,omitempty"`
	ContainerTask bool      `json:"container_task,omitempty"`
	OwnerFD       int       `json:"owner_fd,omitempty"`
}

// A detached helper must not retain project/update leases after its caller dies.
// Only this native owner receives the read end; the caller alone keeps the write
// end. EOF (including SIGKILL of the caller) uses ordinary bounded cancellation.
func watchTaskOwner(fd int, signals chan os.Signal) (func(), error) {
	if fd == 0 {
		return func() {}, nil
	}
	var info syscall.Stat_t
	flags, err := unix.FcntlInt(uintptr(fd), unix.F_GETFL, 0)
	if fd < 3 || err != nil || syscall.Fstat(fd, &info) != nil || info.Mode&syscall.S_IFMT != syscall.S_IFIFO || flags&syscall.O_ACCMODE != syscall.O_RDONLY {
		return nil, fmt.Errorf("invalid command owner descriptor")
	}
	syscall.CloseOnExec(fd)
	if err := syscall.SetNonblock(fd, true); err != nil {
		return nil, err
	}
	owner := os.NewFile(uintptr(fd), "command-owner")
	stop, stopped := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(stopped)
		var value [1]byte
		_, _ = owner.Read(value[:])
		select {
		case signals <- syscall.SIGTERM:
		case <-stop:
		}
	}()
	return func() { close(stop); owner.Close(); <-stopped }, nil
}

// Preparation precedes service acquisition but still owns foreground work.
// Reuse command containment so direct signals cannot leave installers running.
func prepareCommand(command Command, shutdown int) int {
	if shutdown == 0 {
		shutdown = 10
	}
	directory, err := os.MkdirTemp("", "chainman-preparation-")
	if err != nil {
		return exitCode(err)
	}
	defer os.RemoveAll(directory)
	path := filepath.Join(directory, "command.json")
	if err := atomic(path, TaskCommands{Commands: []Command{command}, Shutdown: shutdown}); err != nil {
		return exitCode(err)
	}
	return taskCommand("command", path)
}

// Service-bearing tasks publish their anchor below the private service scope.
// Explicit stop can then recover them even when their original client is gone.
func taskRecoveryState(p Plan) (string, error) {
	gate, e := locked(filepath.Join(p.State, "gate"), false)
	if e != nil {
		return "", e
	}
	defer gate.Close()
	if _, e = os.Stat(filepath.Join(p.State, "stop-request.json")); e == nil {
		return "", servicesStopped
	} else if !os.IsNotExist(e) {
		return "", e
	}
	parent := filepath.Join(p.State, "tasks")
	if e = private(parent); e != nil {
		return "", e
	}
	state := filepath.Join(parent, token())
	return state, private(state)
}

func stopTasks(p Plan) error {
	parent := filepath.Join(p.State, "tasks")
	entries, e := os.ReadDir(parent)
	if os.IsNotExist(e) {
		return nil
	}
	if e != nil {
		return e
	}
	if e = private(parent); e != nil {
		return e
	}
	for _, entry := range entries {
		if !entry.IsDir() || !validName.MatchString(entry.Name()) {
			return fmt.Errorf("invalid task recovery directory")
		}
		state := filepath.Join(parent, entry.Name())
		if e = private(state); e != nil {
			return e
		}
		// The marker precedes the owner read. A task whose launch was delayed
		// until after stop observes it before starting any application process.
		taskPlan := Plan{State: state, Services: map[string]Service{"task": {Shutdown: 10}}}
		if e = serviceStopping(taskPlan, "task", true); e != nil {
			return e
		}
		var spec Service
		if e = readJSON(filepath.Join(state, "task.command.json"), &spec); e == nil {
			if spec.Shutdown < 1 || spec.Shutdown > 300 {
				return fmt.Errorf("invalid task recovery timeout")
			}
			taskPlan.Services["task"] = spec
		} else if !os.IsNotExist(e) {
			return e
		}
		if e = stopOwner(taskPlan, "task"); e != nil {
			return e
		}
	}
	return nil
}

// Forward checked Chainman operation/setup leases into the identity anchor and
// its command sequence, remapping descriptor numbers allocated by os/exec.
func forwardLeases(cmd *exec.Cmd) error {
	ancestors := []int{}
	serviceLeases := []int{}
	if value := os.Getenv("CHAINMAN_SERVICE_LEASE_FDS"); value != "" {
		if e := json.Unmarshal([]byte(value), &serviceLeases); e != nil {
			return e
		}
	}
	if value := os.Getenv("TOOLCHAIN_ANCESTOR_FDS"); value != "" {
		if e := json.Unmarshal([]byte(value), &ancestors); e != nil {
			return e
		}
	}
	vars := map[string]int{}
	for _, name := range []string{"TOOLCHAIN_LOCK_FD", "TOOLCHAIN_GATE_FD", "TOOLCHAIN_COMPAT_FD", "CHAINMAN_SERVICE_CONTEXT_FD", "CHAINMAN_UPDATE_LEASE_FD"} {
		if value := os.Getenv(name); value != "" {
			fd, e := strconv.Atoi(value)
			if e != nil {
				return e
			}
			vars[name] = fd
		}
	}
	selected := map[int]bool{}
	for _, fd := range ancestors {
		selected[fd] = true
	}
	for _, fd := range serviceLeases {
		selected[fd] = true
	}
	for _, fd := range vars {
		selected[fd] = true
	}
	if len(selected) > 128 {
		return fmt.Errorf("too many inherited leases")
	}
	ordered := []int{}
	for fd := range selected {
		var stat syscall.Stat_t
		if fd < 3 || syscall.Fstat(fd, &stat) != nil || stat.Mode&syscall.S_IFMT != syscall.S_IFREG {
			return fmt.Errorf("invalid inherited lease descriptor")
		}
		ordered = append(ordered, fd)
	}
	sort.Ints(ordered)
	remap := map[int]int{}
	for _, fd := range ordered {
		remap[fd] = 3 + len(cmd.ExtraFiles)
		copy, e := syscall.Dup(fd)
		if e != nil {
			closeForwarded(cmd)
			return e
		}
		cmd.ExtraFiles = append(cmd.ExtraFiles, os.NewFile(uintptr(copy), "inherited-lease"))
	}
	env := cmd.Env[:0]
	for _, value := range cmd.Env {
		name, _, _ := strings.Cut(value, "=")
		_, remapped := vars[name]
		if !remapped && name != "TOOLCHAIN_ANCESTOR_FDS" && name != "TOOLCHAIN_OPERATION_ID" && name != "CHAINMAN_SERVICE_LEASE_FDS" {
			env = append(env, value)
		}
	}
	cmd.Env = env
	for name, fd := range vars {
		cmd.Env = append(cmd.Env, name+"="+strconv.Itoa(remap[fd]))
	}
	for i, fd := range ancestors {
		ancestors[i] = remap[fd]
	}
	for i, fd := range serviceLeases {
		serviceLeases[i] = remap[fd]
	}
	if len(serviceLeases) > 0 {
		data, e := json.Marshal(serviceLeases)
		if e != nil {
			return e
		}
		cmd.Env = append(cmd.Env, "CHAINMAN_SERVICE_LEASE_FDS="+string(data))
	}
	data, e := json.Marshal(ancestors)
	if e != nil {
		return e
	}
	if len(vars)+len(ancestors) > 0 {
		cmd.Env = append(cmd.Env, "TOOLCHAIN_ANCESTOR_FDS="+string(data), "TOOLCHAIN_OPERATION_ID="+os.Getenv("TOOLCHAIN_OPERATION_ID"))
		if owner := os.Getenv("CHAINMAN_COMPILER_OWNER"); owner != "" {
			cmd.Env = append(cmd.Env, "CHAINMAN_COMPILER_OWNER="+owner)
		}
	}
	return forwardStorageLeases(cmd)
}

func closeForwarded(cmd *exec.Cmd) {
	for _, file := range cmd.ExtraFiles {
		file.Close()
	}
}

func taskCommand(action, path string) (result int) {
	var task TaskCommands
	if e := readJSON(path, &task); e != nil {
		return exitCode(e)
	}
	if len(task.Commands) == 0 || task.Timeout < 0 || task.Timeout > 86400 || task.Shutdown < 1 || task.Shutdown > 300 {
		return exitCode(fmt.Errorf("invalid task lifetime declaration"))
	}
	for _, command := range task.Commands {
		if _, e := child(command); e != nil {
			return exitCode(e)
		}
	}
	if action == "sequence" {
		if task.OwnerFD != 0 {
			return exitCode(fmt.Errorf("command owner must not enter its workload"))
		}
		// The owner signals this whole process group. Stay alive until the
		// current child has finished its graceful shutdown; exiting here would
		// make the owner immediately signal its still-running descendants again.
		signals := make(chan os.Signal, 8)
		signal.Notify(signals, syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
		defer signal.Stop(signals)
		for _, command := range task.Commands {
			cmd, e := child(command)
			if e != nil {
				return exitCode(e)
			}
			if task.ContainerTask {
				// The native anchor retains host leases for the whole task, and
				// the durable container receipt covers an abruptly lost client.
				// Do not pass those descriptors into the container bootstrap:
				// rootless engine infrastructure (for example aardvark-dns) may
				// outlive both the engine client and its workload container.
				if e = isolateContainerDescriptors(cmd); e != nil {
					return exitCode(e)
				}
			} else if e = forwardLeases(cmd); e != nil {
				return exitCode(e)
			}
			// The native anchor owns service leases through the whole command.
			// Do not advertise host control descriptors through Nix or an engine
			// daemon, which may close them before entering project code.
			env := cmd.Env[:0]
			for _, value := range cmd.Env {
				if !strings.HasPrefix(value, "CHAINMAN_SERVICE_LEASE_FDS=") {
					env = append(env, value)
				}
			}
			cmd.Env = env
			e = startAdmitted(cmd, signals)
			if e == nil {
				e = cmd.Wait()
			}
			closeForwarded(cmd)
			select {
			case sig := <-signals:
				return 128 + int(sig.(syscall.Signal))
			default:
			}
			if e != nil {
				return exitCode(e)
			}
		}
		return 0
	}
	signals := make(chan os.Signal, 8)
	signal.Notify(signals, syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
	defer signal.Stop(signals)
	stopOwner, e := watchTaskOwner(task.OwnerFD, signals)
	if e != nil {
		return exitCode(e)
	}
	defer stopOwner()
	// The private descriptor must neither be inherited by the sequence nor be
	// interpreted there after os/exec remaps the regular lifetime descriptors.
	task.OwnerFD = 0
	state := task.RecoveryState
	if state == "" {
		state, e = os.MkdirTemp("", "chainman-command-")
	} else {
		e = private(state)
	}
	if e != nil {
		return exitCode(e)
	}
	if task.RecoveryState == "" {
		defer os.RemoveAll(state)
	}
	self, e := os.Executable()
	if e != nil {
		return exitCode(e)
	}
	if e = atomic(filepath.Join(state, "sequence.json"), task); e != nil {
		return exitCode(e)
	}
	spec := Service{Command: Command{Argv: []string{self, "sequence", filepath.Join(state, "sequence.json")}, Directory: task.Commands[0].Directory}, Shutdown: task.Shutdown, Timeout: task.Timeout, ForwardLeases: true}
	if e = atomic(filepath.Join(state, "task.command.json"), spec); e != nil {
		return exitCode(e)
	}
	cmd, e := child(Command{Argv: []string{self, "exec", state, "task"}, Directory: task.Commands[0].Directory})
	if e != nil {
		return exitCode(e)
	}
	if e = forwardLeases(cmd); e != nil {
		return exitCode(e)
	}
	defer closeForwarded(cmd)
	terminal, e := taskTerminal(cmd)
	if e != nil {
		return exitCode(e)
	}
	defer func() {
		if err := terminal.close(cmd); err != nil {
			fmt.Fprintln(os.Stderr, "Restore task terminal:", err)
			if result == 0 {
				result = 1
			}
		}
	}()
	changed := make(chan os.Signal, 1)
	signal.Notify(changed, syscall.SIGCHLD)
	defer signal.Stop(changed)
	resumed := make(chan os.Signal, 1)
	signal.Notify(resumed, syscall.SIGCONT)
	defer signal.Stop(resumed)
	select {
	case sig := <-signals:
		return 128 + int(sig.(syscall.Signal))
	default:
	}
	if e = cmd.Start(); e != nil {
		return exitCode(e)
	}
	return waitTask(cmd, terminal, signals, changed, resumed)
}

// os/exec relies on close-on-exec flags for descriptors it did not open.
// Inherited duplicates can be unadvertised (or above the shell's FD range).
// Mark every non-stdio descriptor without closing the anchor's own leases.
// Go-created descriptors already have CLOEXEC; an entry closed since this
// snapshot is harmless. Refuse launch if the boundary cannot be established.
func closeInheritedDescriptors() error {
	directory, err := os.Open("/dev/fd")
	if err != nil {
		return fmt.Errorf("inspect descriptor boundary: %w", err)
	}
	// Darwin's fdescfs lists slots that cannot necessarily be statted. Read
	// names only; ReadDir may attempt fstatat and fail before we can check FDs.
	names, err := directory.Readdirnames(-1)
	directory.Close()
	if err != nil {
		return fmt.Errorf("read descriptor boundary: %w", err)
	}
	for _, name := range names {
		fd, err := strconv.Atoi(name)
		if err != nil || fd < 3 {
			continue
		}
		if _, err = unix.FcntlInt(uintptr(fd), unix.F_SETFD, unix.FD_CLOEXEC); err != nil && !errors.Is(err, syscall.EBADF) {
			return fmt.Errorf("isolate inherited descriptor %d: %w", fd, err)
		}
	}
	return nil
}

// Host descriptor context that is meaningless once no descriptor crosses a boundary.
func descriptorAdvertisement(name string) bool {
	switch name {
	case "TOOLCHAIN_LOCK_FD", "TOOLCHAIN_GATE_FD", "TOOLCHAIN_COMPAT_FD", "TOOLCHAIN_ANCESTOR_FDS",
		"TOOLCHAIN_OPERATION_ID", "CHAINMAN_COMPILER_OWNER", "CHAINMAN_SERVICE_LEASE_FDS",
		"CHAINMAN_SERVICE_CONTEXT_FD", "CHAINMAN_UPDATE_LEASE_FD", "CHAINMAN_STORAGE_FDS":
		return true
	}
	return strings.HasPrefix(name, "CHAINMAN_OPERATION_")
}

// No ExtraFiles are installed at this boundary. Remove the corresponding host
// advertisements as well, including explicit command-environment overrides.
// Paths/tokens used for engine/container recovery and consent remain intact.
func isolateContainerDescriptors(cmd *exec.Cmd) error {
	if err := closeInheritedDescriptors(); err != nil {
		return err
	}
	env := cmd.Env[:0]
	for _, value := range cmd.Env {
		name, _, _ := strings.Cut(value, "=")
		if !descriptorAdvertisement(name) {
			env = append(env, value)
		}
	}
	cmd.Env = env
	return nil
}
