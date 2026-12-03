// Command guest_publisher pumps a checked synthetic CMIP record on loopback.
package main

import (
	"bytes"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"time"
)

func preflight() error {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return err
	}
	defer listener.Close()
	client, err := net.DialTimeout("tcp4", listener.Addr().String(), time.Second)
	if err != nil {
		return err
	}
	defer client.Close()
	accepted, err := listener.Accept()
	if err != nil {
		return err
	}
	accepted.Close()
	fmt.Println("GO_GUEST_SOCKET_PASS")
	return nil
}

func httpsReady(directory string, qemuProduct bool) error {
	cert, err := os.ReadFile(filepath.Join(directory, "comma-fixture.pem"))
	if err != nil {
		return err
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(cert) {
		return errors.New("invalid fixture trust")
	}
	transport := &http.Transport{TLSClientConfig: &tls.Config{
		RootCAs: roots, MinVersion: tls.VersionTLS12,
	}}
	defer transport.CloseIdleConnections()
	client := &http.Client{Transport: transport, Timeout: time.Second,
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse }}
	origin := "https://192.168.240.1:8769"
	if qemuProduct {
		origin = "https://10.0.2.250:8769"
	}
	request, err := http.NewRequest(http.MethodPost, origin+"/v1/offer", bytes.NewBufferString("{}"))
	if err != nil {
		return err
	}
	request.Header.Set("Origin", origin)
	request.Header.Set("Content-Type", "application/json")
	response, err := client.Do(request)
	if err != nil {
		return err
	}
	response.Body.Close()
	if response.StatusCode != http.StatusUnauthorized {
		return errors.New("unexpected HTTPS readiness status")
	}
	fmt.Println("GUEST_HTTPS_READY")
	return nil
}

func load(path string, feed, profile byte) ([]byte, error) {
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, 4097))
	if err != nil {
		return nil, err
	}
	if len(data) < 38 || len(data) > 4096 || string(data[:4]) != "CMIP" ||
		data[4] != 3 || data[5] != 1 || data[6] != feed || data[7] != 1 ||
		data[8] != profile || data[9] != 0 {
		return nil, errors.New("synthetic IDR record has unexpected feed or quality profile")
	}
	total := uint64(binary.BigEndian.Uint32(data[28:32])) +
		uint64(binary.BigEndian.Uint32(data[32:36])) +
		uint64(binary.BigEndian.Uint16(data[36:38]))
	if total != uint64(len(data)-38) {
		return nil, errors.New("malformed CMIP record lengths")
	}
	return data, nil
}

func exists(path string) (bool, error) {
	_, err := os.Stat(path)
	if errors.Is(err, os.ErrNotExist) {
		return false, nil
	}
	return err == nil, err
}

func publish(directory string, three bool) error {
	names := []string{"fixture.cmip"}
	feedNames := []string{"ui"}
	profiles := []byte{0}
	if three {
		names = append(names, "fixture-wide.cmip", "fixture-narrow.cmip")
		feedNames = append(feedNames, "wide", "narrow")
		profiles = append(profiles, 0, 0)
		for _, feed := range []string{"ui", "wide", "narrow"} {
			names = append(names, "fixture-secondary-"+feed+".cmip")
			feedNames = append(feedNames, feed)
			profiles = append(profiles, 1)
		}
	}
	records := make([][]byte, len(names))
	for i, name := range names {
		feedIndex := byte(i)
		profile := profiles[i]
		if three && i >= 3 {
			feedIndex = byte(i - 3)
		}
		value, err := load(filepath.Join(directory, name), feedIndex, profile)
		if err != nil {
			return err
		}
		records[i] = value
	}
	conn, err := net.DialTimeout("tcp4", "127.0.0.1:8768", 3*time.Second)
	if err != nil {
		return err
	}
	defer conn.Close()
	clock := time.Now()
	ticker := time.NewTicker(50 * time.Millisecond)
	defer ticker.Stop()
	until := clock.Add(120 * time.Second)
	var sequence uint64
	for now := range ticker.C {
		if now.After(until) {
			return errors.New("fixture publisher expired")
		}
		paused, err := exists(filepath.Join(directory, "pause"))
		if err != nil {
			return err
		}
		resumed, err := exists(filepath.Join(directory, "resume"))
		if err != nil {
			return err
		}
		if paused && !resumed {
			continue
		}
		sequence++
		for index, data := range records {
			// Model the actual secondary profile's lower frame rate.
			if three && ((profiles[index] == 1 && (sequence-1)%4 != 0) ||
				(profiles[index] == 0 && (sequence-1)%2 != 0)) {
				continue
			}
			feedPaused, err := exists(filepath.Join(directory, "pause-"+feedNames[index]))
			if err != nil {
				return err
			}
			feedResumed, err := exists(filepath.Join(directory, "resume-"+feedNames[index]))
			if err != nil {
				return err
			}
			if feedPaused && !feedResumed {
				continue
			}
			binary.BigEndian.PutUint64(data[12:20], sequence)
			binary.BigEndian.PutUint64(data[20:28], uint64(now.Sub(clock).Nanoseconds()))
			if err := conn.SetWriteDeadline(time.Now().Add(time.Second)); err != nil {
				return err
			}
			if count, err := conn.Write(data); err != nil || count != len(data) {
				return errors.New("CMIP publisher write failed")
			}
		}
		if sequence == 1 {
			fmt.Println("GUEST_PUBLISHER_READY")
		}
	}
	return nil
}

func main() {
	check := flag.Bool("preflight", false, "probe loopback TCP and exit")
	ready := flag.Bool("https-ready", false, "verify the isolated fixture HTTPS listener")
	qemuProduct := flag.Bool("qemu-product", false, "use the disposable QEMU product readiness address")
	three := flag.Bool("three-public-feeds", false, "send three fixed synthetic fixture records")
	directory := flag.String("fixture-dir", "", "protected temporary fixture directory")
	flag.Parse()
	var err error
	switch {
	case *check && !*ready && *directory == "":
		err = preflight()
	case !*check && *ready && *directory != "":
		err = httpsReady(*directory, *qemuProduct)
	case !*check && !*ready && *directory != "":
		err = publish(*directory, *three)
	default:
		err = errors.New("specify exactly one of -preflight or -fixture-dir")
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "Guest publisher:", err)
		os.Exit(1)
	}
}
