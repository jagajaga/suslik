// SPDX-License-Identifier: AGPL-3.0-only

package main

import (
	"testing"

	"github.com/iyear/tdl/pkg/tclient"
)

const ownHash = "0123456789abcdef0123456789abcdef"

func env(m map[string]string) func(string) string { return func(k string) string { return m[k] } }

func TestEveryApplicationIsTheOwnersOne(t *testing.T) {
	if err := useOwnApp(env(map[string]string{"TG_API_ID": "12345", "TG_API_HASH": ownHash}),
		[]string{"login", "-T", "qr"}); err != nil {
		t.Fatal(err)
	}
	if len(tclient.Apps) == 0 {
		t.Fatal("tdl knows no application")
	}
	for name, app := range tclient.Apps {
		if app.AppID != 12345 || app.AppHash != ownHash {
			t.Fatalf("%s: %d", name, app.AppID)
		}
	}
	// what a session records it signed in as resolves to the owner's application too
	for _, recorded := range []string{tclient.AppDesktop, tclient.AppBuiltin} {
		if tclient.Apps[recorded].AppID != 12345 {
			t.Fatalf("%s is not the owner's application", recorded)
		}
	}
}

func TestNoBuiltInApplicationWithoutTheKeys(t *testing.T) {
	for _, m := range []map[string]string{{}, {"TG_API_ID": "12345"}, {"TG_API_HASH": ownHash},
		{"TG_API_ID": "x", "TG_API_HASH": ownHash}, {"TG_API_ID": "1", "TG_API_HASH": "short"}} {
		for _, args := range [][]string{{"login", "-T", "qr"}, {"chat", "ls"}, {"--ns", "x", "chat", "export"}} {
			if err := useOwnApp(env(m), args); err == nil {
				t.Fatalf("%v %v: started without the owner's application", m, args)
			}
		}
	}
	for _, args := range [][]string{{}, {"version"}, {"help"}, {"chat", "ls", "--help"}} {
		if err := useOwnApp(env(nil), args); err != nil {
			t.Fatalf("%v: %v", args, err)
		}
	}
}
