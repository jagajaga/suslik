// SPDX-License-Identifier: AGPL-3.0-only

// tdl: the export tool (github.com/iyear/tdl, AGPL-3.0, the version go.mod pins), unchanged but for one
// thing: it presents the owner's own Telegram application (TG_API_ID, TG_API_HASH from my.telegram.org)
// instead of the applications built into it. Upstream signs in as Telegram Desktop's api_id 2040; Telegram
// ends sessions of that application that run from a server (AUTH_KEY_UNREGISTERED within a day or two).
// So every command that talks to Telegram, the sign-in first, refuses to start without the owner's
// application: it never falls back to a built-in one.
package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/signal"
	"regexp"
	"strconv"

	surveyterm "github.com/AlecAivazis/survey/v2/terminal"
	"github.com/fatih/color"
	"go.etcd.io/bbolt"

	"github.com/iyear/tdl/cmd"
	"github.com/iyear/tdl/pkg/tclient"
)

// The Telegram application the helpers present: TG_API_ID and TG_API_HASH from
// my.telegram.org (docs/modules/telegram.md). Nothing is built in.
var apiHash = regexp.MustCompile(`^[0-9a-f]{32}$`)

func appCredentials(getenv func(string) string) (int, string, error) {
	idText, hash := getenv("TG_API_ID"), getenv("TG_API_HASH")
	if idText == "" || hash == "" {
		return 0, "", errors.New("TG_API_ID and TG_API_HASH must be set: the api_id and api_hash of " +
			"the Telegram application the session signed in with (docs/modules/telegram.md)")
	}
	id, err := strconv.Atoi(idText)
	if err != nil || id <= 0 {
		return 0, "", fmt.Errorf("TG_API_ID must be a positive number")
	}
	if !apiHash.MatchString(hash) {
		return 0, "", fmt.Errorf("TG_API_HASH must be 32 lowercase hexadecimal characters")
	}
	return id, hash, nil
}

// offline: the commands that never reach Telegram (help, version, completion), which run without the keys.
func offline(args []string) bool {
	if len(args) == 0 {
		return true
	}
	for _, a := range args {
		if a == "-h" || a == "--help" {
			return true
		}
	}
	switch args[0] {
	case "help", "version", "completion":
		return true
	}
	return false
}

// useOwnApp makes every application tdl knows ("builtin", "desktop": what a session records it signed in
// as) the owner's, so a sign-in creates the session under it and every later command presents it.
func useOwnApp(getenv func(string) string, args []string) error {
	if offline(args) {
		return nil
	}
	id, hash, err := appCredentials(getenv)
	if err != nil {
		return err
	}
	for name := range tclient.Apps {
		tclient.Apps[name] = tclient.App{AppID: id, AppHash: hash}
	}
	return nil
}

func main() {
	if err := useOwnApp(os.Getenv, os.Args[1:]); err != nil {
		color.Red("Error: %s", err)
		os.Exit(2)
	}

	// upstream's main.go from here on
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt)
	defer cancel()

	humanizeErrors := map[error]string{
		bbolt.ErrTimeout:        "Current database is used by another process, please terminate it first",
		surveyterm.InterruptErr: "Interrupted",
	}

	if err := cmd.New().ExecuteContext(ctx); err != nil {
		for e, m := range humanizeErrors {
			if errors.Is(err, e) {
				color.Red("%s", m)
				os.Exit(1)
			}
		}

		color.Red("Error: %+v", err)
		os.Exit(1)
	}
}
