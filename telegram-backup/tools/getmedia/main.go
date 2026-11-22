// SPDX-License-Identifier: AGPL-3.0-only

// getmedia: download Telegram media directly from the references captured in a tdl
// `chat export --raw` JSON, instead of re-fetching each message (which returns nothing for
// the dialog of a deleted account). Reads the session the export tool keeps (session.go).
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/gotd/td/telegram/downloader"
	"github.com/gotd/td/tg"
)

type photoSize struct {
	Type string `json:"Type"`
	W    int    `json:"W"`
}
type photo struct {
	ID            int64       `json:"ID"`
	AccessHash    int64       `json:"AccessHash"`
	FileReference []byte      `json:"FileReference"`
	Sizes         []photoSize `json:"Sizes"`
}
type document struct {
	ID            int64  `json:"ID"`
	AccessHash    int64  `json:"AccessHash"`
	FileReference []byte `json:"FileReference"`
}
type media struct {
	Photo    *photo    `json:"Photo"`
	Document *document `json:"Document"`
}
type rawMsg struct {
	Media *media `json:"Media"`
}
type message struct {
	ID   int     `json:"id"`
	File string  `json:"file"`
	Raw  *rawMsg `json:"raw"`
}
type export struct {
	Messages []message `json:"messages"`
}

// bestThumb is the widest size of a photo (the last one listed when none has a width).
func bestThumb(sizes []photoSize) string {
	best, bw := "", -1
	for _, s := range sizes {
		if s.W > bw {
			bw, best = s.W, s.Type
		}
	}
	if best == "" && len(sizes) > 0 {
		best = sizes[len(sizes)-1].Type
	}
	return best
}

func sanitize(s string) string {
	s = strings.ReplaceAll(s, "/", "_")
	s = strings.ReplaceAll(s, "\x00", "")
	if s == "" {
		s = "file"
	}
	return s
}

// location is where a message's media can be downloaded from (nil: no media we fetch).
func location(m message) tg.InputFileLocationClass {
	if m.Raw == nil || m.Raw.Media == nil {
		return nil
	}
	switch {
	case m.Raw.Media.Photo != nil:
		p := m.Raw.Media.Photo
		return &tg.InputPhotoFileLocation{ID: p.ID, AccessHash: p.AccessHash, FileReference: p.FileReference, ThumbSize: bestThumb(p.Sizes)}
	case m.Raw.Media.Document != nil:
		d := m.Raw.Media.Document
		return &tg.InputDocumentFileLocation{ID: d.ID, AccessHash: d.AccessHash, FileReference: d.FileReference}
	}
	return nil
}

func main() {
	storagePath := flag.String("storage", "", "session storage dir (contains the namespace file)")
	ns := flag.String("ns", "default", "namespace")
	exportPath := flag.String("export", "", "export.json path")
	outDir := flag.String("dir", "", "output dir")
	dialogID := flag.String("dialog", "", "dialog id, used as filename prefix")
	limit := flag.Int("limit", 0, "max files to download (0 = all)")
	flag.Parse()

	data, err := os.ReadFile(*exportPath)
	if err != nil {
		log.Fatalf("read export: %v", err)
	}
	var exp export
	if err := json.Unmarshal(data, &exp); err != nil {
		log.Fatalf("parse export: %v", err)
	}
	if err := os.MkdirAll(*outDir, 0o755); err != nil {
		log.Fatalf("mkdir: %v", err)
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

	got, fail, skip := 0, 0, 0
	ctx := context.Background()
	runErr := client.Run(ctx, func(ctx context.Context) error {
		api := client.API()
		d := downloader.NewDownloader()
		for _, m := range exp.Messages {
			loc := location(m)
			if loc == nil {
				continue
			}
			out := filepath.Join(*outDir, fmt.Sprintf("%s_%d_%s", *dialogID, m.ID, sanitize(m.File)))
			if fi, statErr := os.Stat(out); statErr == nil && fi.Size() > 0 {
				skip++
				continue
			}
			dctx, cancel := context.WithTimeout(ctx, 5*time.Minute)
			_, derr := d.Download(api, loc).ToPath(dctx, out)
			cancel()
			if derr != nil {
				fail++
				fmt.Printf("FAIL msg %d: %v\n", m.ID, derr)
				_ = os.Remove(out)
			} else {
				got++
			}
			if *limit > 0 && got >= *limit {
				break
			}
		}
		return nil
	})
	if runErr != nil {
		log.Fatalf("run: %v", runErr)
	}
	fmt.Printf("DONE: downloaded=%d failed=%d skipped=%d\n", got, fail, skip)
}
