// SPDX-License-Identifier: AGPL-3.0-only

// getchatmembers: print a basic group's members (id, name, username) as JSON. Reads the session the export
// tool keeps (session.go); one read-only call (messages.getFullChat). The export tool's own "chat users"
// covers channels and supergroups only. Used by bin/export-groups.py for meeting-sync's speaker matching.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"os"

	"github.com/gotd/td/tg"
)

type member struct {
	ID       int64  `json:"id"`
	First    string `json:"first"`
	Last     string `json:"last"`
	Username string `json:"username"`
	Bot      bool   `json:"bot"`
}

// members lists the group's participants that are users (not deleted), in Telegram's order.
func members(res *tg.MessagesChatFull) ([]member, error) {
	full, ok := res.FullChat.(*tg.ChatFull)
	if !ok {
		return nil, fmt.Errorf("not a basic group (%T)", res.FullChat)
	}
	ps, ok := full.Participants.(*tg.ChatParticipants)
	if !ok {
		return nil, fmt.Errorf("participants are hidden (%T)", full.Participants)
	}
	in := make(map[int64]bool, len(ps.Participants))
	for _, p := range ps.Participants {
		switch x := p.(type) {
		case *tg.ChatParticipant:
			in[x.UserID] = true
		case *tg.ChatParticipantAdmin:
			in[x.UserID] = true
		case *tg.ChatParticipantCreator:
			in[x.UserID] = true
		}
	}
	out := make([]member, 0, len(in))
	for _, u := range res.Users {
		user, ok := u.(*tg.User)
		if !ok || user.Deleted || !in[user.ID] {
			continue
		}
		out = append(out, member{ID: user.ID, First: user.FirstName, Last: user.LastName, Username: user.Username, Bot: user.Bot})
	}
	return out, nil
}

func main() {
	storagePath := flag.String("storage", "config/session", "session storage dir (contains the namespace file)")
	ns := flag.String("ns", "default", "namespace")
	chatID := flag.Int64("chat", 0, "basic group id (as in the export's PeerID.ChatID)")
	flag.Parse()
	if *chatID <= 0 {
		log.Fatal("-chat <id> is required")
	}

	store, err := openSession(*storagePath, *ns)
	if err != nil {
		log.Fatal(err)
	}
	defer store.Close()
	client, err := newClient(store)
	if err != nil {
		log.Fatal(err)
	}
	ctx := context.Background()
	if err := client.Run(ctx, func(ctx context.Context) error {
		res, err := client.API().MessagesGetFullChat(ctx, *chatID)
		if err != nil {
			return err
		}
		out, err := members(res)
		if err != nil {
			return err
		}
		enc := json.NewEncoder(os.Stdout)
		enc.SetIndent("", " ")
		return enc.Encode(out)
	}); err != nil {
		log.Fatalf("run: %v", err)
	}
}
