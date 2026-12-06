// Command mici_fixture enables a disposable media fixture and issues a one-time
// pairing PIN through the owner's local socket. It is test tooling only.
package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"time"
)

type miciResponse struct {
	OK                 bool   `json:"ok"`
	Enabled            bool   `json:"enabled"`
	PairCode           string `json:"pair_code"`
	PairExpiresSeconds int    `json:"pair_expires_seconds"`
}

func exchange(path, request string) (miciResponse, error) {
	var response miciResponse
	connection, err := net.DialTimeout("unix", path, time.Second)
	if err != nil {
		return response, err
	}
	defer connection.Close()
	if err := connection.SetDeadline(time.Now().Add(time.Second)); err != nil {
		return response, err
	}
	if _, err := fmt.Fprintln(connection, request); err != nil {
		return response, err
	}
	line, err := bufio.NewReaderSize(connection, 4097).ReadBytes('\n')
	if err != nil || len(line) > 4096 {
		return response, errors.New("invalid local response")
	}
	if err := json.Unmarshal(line, &response); err != nil {
		return response, errors.New("invalid local response")
	}
	return response, nil
}

func issue(path string) (string, error) {
	clean := filepath.Clean(path)
	if !strings.HasPrefix(clean, "/data/local/tmp/comma-lan-") || clean == "/data/local/tmp/comma-lan-" ||
		!strings.HasSuffix(clean, "/private/mici.sock") {
		return "", errors.New("expected the isolated product UI fixture socket")
	}
	enabled, err := exchange(clean, `{"schema":1,"action":"set_enabled","enabled":true}`)
	if err != nil || !enabled.OK || !enabled.Enabled {
		return "", errors.New("synthetic media admission failed")
	}
	issued, err := exchange(clean, `{"schema":1,"action":"issue_pairing","target":"gen5w"}`)
	if err != nil || !issued.OK || issued.PairExpiresSeconds <= 0 || len(issued.PairCode) != 8 {
		return "", errors.New("synthetic pairing PIN was unavailable")
	}
	for _, digit := range issued.PairCode {
		if digit < '0' || digit > '9' {
			return "", errors.New("synthetic pairing PIN was invalid")
		}
	}
	return issued.PairCode, nil
}

func main() {
	path := flag.String("issue-test-pairing", "", "issue a PIN for the isolated product UI fixture")
	flag.Parse()
	if *path == "" || flag.NArg() != 0 {
		fmt.Fprintln(os.Stderr, "fixture mode required")
		os.Exit(2)
	}
	code, err := issue(*path)
	if err != nil {
		fmt.Fprintln(os.Stderr, "synthetic pairing setup failed")
		os.Exit(1)
	}
	// The host runner captures this value into its private temporary fixture and
	// never prints or stores it outside the disposable test directory.
	fmt.Printf("PRODUCT_UI_PAIR_PIN=%s\n", code[:4]+"-"+code[4:])
}
