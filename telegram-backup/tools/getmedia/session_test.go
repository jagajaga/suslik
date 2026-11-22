// SPDX-License-Identifier: AGPL-3.0-only

package main

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gotd/td/bin"
	"github.com/gotd/td/tgerr"
	"go.etcd.io/bbolt"
)

// A store laid out like the export tool's: <dir>/<ns>, bucket <ns>, keys "session" and "app".
func fakeStore(t *testing.T, ns string, pairs map[string]string) string {
	t.Helper()
	dir := t.TempDir()
	db, err := bbolt.Open(filepath.Join(dir, ns), 0o600, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if err := db.Update(func(tx *bbolt.Tx) error {
		b, err := tx.CreateBucketIfNotExists([]byte(ns))
		if err != nil {
			return err
		}
		for k, v := range pairs {
			if err := b.Put([]byte(k), []byte(v)); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	return dir
}

func TestSessionIsReadAndWrittenInPlace(t *testing.T) {
	dir := fakeStore(t, "default", map[string]string{"session": `{"Version":1}`, "app": "desktop"})
	s, err := openSession(dir, "default")
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	if got, _ := s.LoadSession(ctx); string(got) != `{"Version":1}` {
		t.Fatalf("load: %q", got)
	}
	if s.App() != "desktop" {
		t.Fatalf("app: %q", s.App())
	}
	if err := s.StoreSession(ctx, []byte(`{"Version":2}`)); err != nil {
		t.Fatal(err)
	}
	_ = s.Close()
	s, err = openSession(dir, "default")
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	if got, _ := s.LoadSession(ctx); string(got) != `{"Version":2}` {
		t.Fatalf("reload: %q", got)
	}
}

func TestNoSessionNoClient(t *testing.T) {
	for name, dir := range map[string]string{
		"no file":      t.TempDir(),
		"not signed in": fakeStore(t, "default", map[string]string{"app": "desktop"}),
		"other bucket": fakeStore(t, "other", map[string]string{"session": "x"}),
	} {
		if name == "other bucket" {
			// the file is named after the namespace; here it holds another namespace's bucket
			if err := renameStore(dir, "other", "default"); err != nil {
				t.Fatal(err)
			}
		}
		if _, err := openSession(dir, "default"); err == nil {
			t.Errorf("%s: opened", name)
		}
	}
	if _, err := openSession(t.TempDir(), "../x"); err == nil || !strings.Contains(err.Error(), "plain name") {
		t.Errorf("a path as namespace: %v", err)
	}
}

func renameStore(dir, from, to string) error {
	return os.Rename(filepath.Join(dir, from), filepath.Join(dir, to))
}

func TestCredentialsComeFromTheEnvironmentOnly(t *testing.T) {
	env := func(m map[string]string) func(string) string { return func(k string) string { return m[k] } }
	good := "0123456789abcdef0123456789abcdef"
	if id, hash, err := appCredentials(env(map[string]string{"TG_API_ID": "12345", "TG_API_HASH": good})); err != nil || id != 12345 || hash != good {
		t.Fatalf("good: %d %q %v", id, hash, err)
	}
	for _, m := range []map[string]string{
		{}, {"TG_API_ID": "12345"}, {"TG_API_HASH": good}, {"TG_API_ID": "x", "TG_API_HASH": good},
		{"TG_API_ID": "-1", "TG_API_HASH": good}, {"TG_API_ID": "1", "TG_API_HASH": "short"},
		{"TG_API_ID": "1", "TG_API_HASH": strings.ToUpper(good)},
	} {
		if _, _, err := appCredentials(env(m)); err == nil {
			t.Errorf("accepted %v", m)
		}
	}
}

type countingInvoker struct {
	calls int
	errs  []error
}

func (c *countingInvoker) Invoke(context.Context, bin.Encoder, bin.Decoder) error {
	c.calls++
	if c.calls <= len(c.errs) {
		return c.errs[c.calls-1]
	}
	return nil
}

func TestPatienceRetriesOnlyWhatIsWorthIt(t *testing.T) {
	invoke := func(tries int, maxWait time.Duration, errs ...error) (int, error) {
		c := &countingInvoker{errs: errs}
		err := patience(tries, maxWait).Handle(c)(context.Background(), nil, nil)
		return c.calls, err
	}
	if n, err := invoke(5, time.Minute, tgerr.New(500, "RPC_CALL_FAIL")); n != 2 || err != nil {
		t.Errorf("transient: %d calls, %v", n, err)
	}
	if n, err := invoke(5, time.Minute, tgerr.New(420, "FLOOD_WAIT_0")); n != 2 || err != nil {
		t.Errorf("flood wait: %d calls, %v", n, err)
	}
	if n, err := invoke(5, time.Second, tgerr.New(420, "FLOOD_WAIT_3600")); n != 1 || err == nil {
		t.Errorf("a wait longer than allowed: %d calls, %v", n, err)
	}
	if n, err := invoke(5, time.Minute, tgerr.New(400, "FILE_REFERENCE_EXPIRED")); n != 1 || err == nil {
		t.Errorf("a refusal: %d calls, %v", n, err)
	}
	if n, err := invoke(2, time.Minute, errors.New("x"), tgerr.New(500, "RPC_CALL_FAIL")); n != 1 || err == nil {
		t.Errorf("a plain error: %d calls, %v", n, err)
	}
	if n, err := invoke(2, time.Minute, tgerr.New(500, "RPC_CALL_FAIL"), tgerr.New(500, "RPC_CALL_FAIL")); n != 2 || err == nil {
		t.Errorf("tries are bounded: %d calls, %v", n, err)
	}
}
