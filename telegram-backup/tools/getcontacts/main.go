// SPDX-License-Identifier: AGPL-3.0-only

// getcontacts: print the signed-in account's saved Telegram contacts (name, phone, username)
// as JSON. Reads the session the export tool keeps (session.go); one read-only call.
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

type contact struct {
	ID       int64  `json:"id"`
	First    string `json:"first"`
	Last     string `json:"last"`
	Phone    string `json:"phone"`
	Username string `json:"username"`
	Mutual   bool   `json:"mutual"`
}

func contacts(res tg.ContactsContactsClass) ([]contact, error) {
	cc, ok := res.(*tg.ContactsContacts)
	if !ok {
		return nil, fmt.Errorf("unexpected contacts result type %T", res)
	}
	mutual := make(map[int64]bool, len(cc.Contacts))
	for _, ct := range cc.Contacts {
		mutual[ct.UserID] = ct.Mutual
	}
	out := make([]contact, 0, len(cc.Users))
	for _, u := range cc.Users {
		user, ok := u.(*tg.User)
		if !ok || user.Deleted {
			continue
		}
		out = append(out, contact{
			ID: user.ID, First: user.FirstName, Last: user.LastName,
			Phone: user.Phone, Username: user.Username, Mutual: mutual[user.ID],
		})
	}
	return out, nil
}

func main() {
	storagePath := flag.String("storage", "config/session", "session storage dir (contains the namespace file)")
	ns := flag.String("ns", "default", "namespace")
	flag.Parse()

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
		res, err := client.API().ContactsGetContacts(ctx, 0)
		if err != nil {
			return err
		}
		out, err := contacts(res)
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
