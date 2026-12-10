package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"strings"
	"testing"
)

func TestLoggerFollowsTheLogContract(t *testing.T) {
	var out bytes.Buffer
	l := newLogger(&out, "info")
	l.Debug("hidden")
	l.Info("instance_registered", "id", "web-172.20.0.9", "error", errors.New("boom"))

	lines := strings.Split(strings.TrimSpace(out.String()), "\n")
	if len(lines) != 1 {
		t.Fatalf("debug no se escribe con nivel info: %q", out.String())
	}
	var entry map[string]any
	if err := json.Unmarshal([]byte(lines[0]), &entry); err != nil {
		t.Fatal(err)
	}
	want := map[string]any{"level": "info", "service": "registrar", "message": "instance_registered",
		"id": "web-172.20.0.9", "error": "boom"}
	for key, value := range want {
		if entry[key] != value {
			t.Fatalf("%s = %v, want %v (entry %v)", key, entry[key], value, entry)
		}
	}
	if _, ok := entry["timestamp"].(string); !ok {
		t.Fatalf("falta timestamp: %v", entry)
	}
	for _, key := range []string{"time", "msg"} {
		if _, ok := entry[key]; ok {
			t.Fatalf("la clave %q no es del contrato: %v", key, entry)
		}
	}
}

func TestLoggerLevels(t *testing.T) {
	var out bytes.Buffer
	l := newLogger(&out, "warn")
	l.Info("x")
	l.Warn("y")
	l.Error("z")
	if got := strings.Count(out.String(), "\n"); got != 2 || !strings.Contains(out.String(), `"level":"error"`) ||
		!strings.Contains(out.String(), `"level":"warn"`) {
		t.Fatalf("out = %s", out.String())
	}

	out.Reset()
	l = newLogger(&out, "noisy")
	l.Debug("x")
	l.Info("y")
	if strings.Count(out.String(), "\n") != 1 {
		t.Fatalf("un nivel desconocido vale como info: %s", out.String())
	}
}
