package main

import (
	"io"
	"log/slog"
	"strings"
)

// validLevels are the LOG_LEVEL values the contract allows (ADR 0021).
var validLevels = map[string]slog.Level{
	"debug": slog.LevelDebug,
	"info":  slog.LevelInfo,
	"warn":  slog.LevelWarn,
	"error": slog.LevelError,
}

// newLogger writes one JSON line per event to w with the keys of the contract (ADR 0021):
// timestamp, level (lowercase), service and message, as sync-core does. An unknown level means info.
func newLogger(w io.Writer, level string) *slog.Logger {
	minimum, ok := validLevels[level]
	if !ok {
		minimum = slog.LevelInfo
	}
	handler := slog.NewJSONHandler(w, &slog.HandlerOptions{
		Level: minimum,
		ReplaceAttr: func(groups []string, attr slog.Attr) slog.Attr {
			if len(groups) > 0 {
				return attr
			}
			switch attr.Key {
			case slog.TimeKey:
				attr.Key = "timestamp"
			case slog.MessageKey:
				attr.Key = "message"
			case slog.LevelKey:
				attr.Value = slog.StringValue(strings.ToLower(attr.Value.String()))
			}
			return attr
		},
	})
	return slog.New(handler).With("service", "registrar")
}
