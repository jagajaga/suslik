// SPDX-License-Identifier: AGPL-3.0-only

// This file is the same in every tool here (tests/test_go_tools.py keeps it so).

package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"time"

	"github.com/gotd/td/bin"
	"github.com/gotd/td/telegram"
	"github.com/gotd/td/tg"
	"github.com/gotd/td/tgerr"
	"go.etcd.io/bbolt"
)

// The session the export tool (tdl) signed in with, used in place.
//
// Its format: the storage directory holds one bbolt database per namespace, a file named
// after the namespace. The database has one bucket, also named after the namespace. In it,
// key "session" holds the MTProto session exactly as the gotd client stores it (JSON), and
// key "app" the name of the application the session signed in as. Reading and writing that
// one key is all the helpers need: they never sign in, so they never create a session.
const (
	sessionKey = "session"
	appKey     = "app"
)

type boltSession struct {
	db     *bbolt.DB
	bucket []byte
}

// openSession opens <dir>/<ns>. It fails when there is no such file or no stored session:
// the helpers must not start a client that would try to sign in.
func openSession(dir, ns string) (*boltSession, error) {
	if ns == "" || filepath.Base(ns) != ns {
		return nil, fmt.Errorf("namespace %q: expected a plain name", ns)
	}
	path := filepath.Join(dir, ns)
	if _, err := os.Stat(path); err != nil {
		return nil, fmt.Errorf("no session store at %s (sign in with tdl first): %w", path, err)
	}
	// The export tool holds the file locked while it runs; wait a little, then give up.
	db, err := bbolt.Open(path, 0o600, &bbolt.Options{Timeout: 5 * time.Second})
	if err != nil {
		return nil, fmt.Errorf("open %s: %w", path, err)
	}
	s := &boltSession{db: db, bucket: []byte(ns)}
	if v, err := s.get(sessionKey); err != nil || len(v) == 0 {
		_ = db.Close()
		if err == nil {
			err = errors.New("no session stored: not signed in")
		}
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	return s, nil
}

func (s *boltSession) get(key string) ([]byte, error) {
	var out []byte
	err := s.db.View(func(tx *bbolt.Tx) error {
		b := tx.Bucket(s.bucket)
		if b == nil {
			return fmt.Errorf("no bucket %q: not a session store", s.bucket)
		}
		if v := b.Get([]byte(key)); v != nil {
			out = append([]byte(nil), v...)
		}
		return nil
	})
	return out, err
}

// App is the application name the store records ("" when it records none).
func (s *boltSession) App() string {
	v, _ := s.get(appKey)
	return string(v)
}

func (s *boltSession) Close() error { return s.db.Close() }

// LoadSession and StoreSession make the store a telegram.SessionStorage.
func (s *boltSession) LoadSession(context.Context) ([]byte, error) { return s.get(sessionKey) }

func (s *boltSession) StoreSession(_ context.Context, data []byte) error {
	return s.db.Update(func(tx *bbolt.Tx) error {
		b := tx.Bucket(s.bucket)
		if b == nil {
			return fmt.Errorf("no bucket %q", s.bucket)
		}
		return b.Put([]byte(sessionKey), data)
	})
}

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

// How the client describes itself in the account's list of devices. The same values the
// export tool sends, so the helpers do not change what that list shows for the session.
var device = telegram.DeviceConfig{
	DeviceModel:    "Desktop",
	SystemVersion:  "Windows 10",
	AppVersion:     "4.2.4 x64",
	LangCode:       "en",
	SystemLangCode: "en-US",
	LangPack:       "tdesktop",
}

// Errors on Telegram's side that are worth one more try, as opposed to a refusal.
var transient = []string{"Timedout", "No workers running", "RPC_CALL_FAIL", "RPC_MCGET_FAIL",
	"WORKER_BUSY_TOO_LONG_RETRY", "memory limit exit"}

// patience waits out FLOOD_WAIT (as long as Telegram asks, up to maxWait) and retries the
// transient errors above, at most `tries` times per call.
func patience(tries int, maxWait time.Duration) telegram.Middleware {
	return telegram.MiddlewareFunc(func(next tg.Invoker) telegram.InvokeFunc {
		return func(ctx context.Context, input bin.Encoder, output bin.Decoder) error {
			for attempt := 1; ; attempt++ {
				err := next.Invoke(ctx, input, output)
				if err == nil || attempt >= tries {
					return err
				}
				wait := time.Second
				if d, ok := tgerr.AsFloodWait(err); ok {
					if d > maxWait {
						return err
					}
					wait = d + time.Second
				} else if !tgerr.Is(err, transient...) {
					return err
				}
				select {
				case <-ctx.Done():
					return ctx.Err()
				case <-time.After(wait):
				}
			}
		}
	})
}

// newClient builds the client over the stored session.
func newClient(store *boltSession) (*telegram.Client, error) {
	id, hash, err := appCredentials(os.Getenv)
	if err != nil {
		return nil, err
	}
	return telegram.NewClient(id, hash, telegram.Options{
		SessionStorage: store,
		Device:         device,
		Middlewares:    []telegram.Middleware{patience(5, 10*time.Minute)},
		RetryInterval:  5 * time.Second,
		MaxRetries:     5,
		DialTimeout:    10 * time.Second,
	}), nil
}
