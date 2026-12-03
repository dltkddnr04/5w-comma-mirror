// Command annexb-dev is a loopback-only development harness for explicit
// Annex-B H.264 access-unit ingestion and browser playback.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"mime"
	"net"
	"net/http"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	webrtcmirror "github.com/dltkddnr04/5w-comma-mirror/webrtc"
)

const (
	maxConfigBytes = 64 << 10
	maxAUBytes     = 1 << 20
	maxRequestBody = maxConfigBytes + maxAUBytes
	maxConcurrent  = 4
)

type codecConfig struct {
	sps []byte
	pps []byte
}

type sourceKey struct {
	feed    string
	profile webrtcmirror.Profile
}

type ingestService struct {
	broker  *webrtcmirror.Broker
	mu      sync.Mutex
	config  map[sourceKey]codecConfig
	seq     map[sourceKey]uint64
	started time.Time
	active  chan struct{}
}

func newIngestService(broker *webrtcmirror.Broker) *ingestService {
	return &ingestService{
		broker:  broker,
		config:  make(map[sourceKey]codecConfig),
		seq:     make(map[sourceKey]uint64),
		started: time.Now(),
		active:  make(chan struct{}, maxConcurrent),
	}
}

func (i *ingestService) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "POST required", http.StatusMethodNotAllowed)
		return
	}
	feed := r.PathValue("feed")
	if feed != "ui" && feed != "wide" && feed != "narrow" {
		http.Error(w, "development ingest supports ui, wide, and narrow only", http.StatusForbidden)
		return
	}
	profileText := r.Header.Get("X-Comma-Profile")
	profile := webrtcmirror.Profile(profileText)
	if profile != webrtcmirror.Primary && profile != webrtcmirror.Secondary {
		http.Error(w, "X-Comma-Profile must be primary or secondary", http.StatusBadRequest)
		return
	}
	mediaType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if err != nil || mediaType != "video/h264" {
		http.Error(w, "Content-Type must be video/h264", http.StatusUnsupportedMediaType)
		return
	}
	if r.ContentLength > maxRequestBody {
		http.Error(w, "Annex-B access unit exceeds input limit", http.StatusRequestEntityTooLarge)
		return
	}
	select {
	case i.active <- struct{}{}:
		defer func() { <-i.active }()
	default:
		http.Error(w, "ingest concurrency limit reached", http.StatusServiceUnavailable)
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, maxRequestBody)
	defer r.Body.Close()
	data, err := io.ReadAll(r.Body)
	if err != nil {
		http.Error(w, "could not read bounded Annex-B body", http.StatusRequestEntityTooLarge)
		return
	}
	if len(data) == 0 {
		http.Error(w, "empty Annex-B body", http.StatusBadRequest)
		return
	}
	nals, err := splitAnnexB(data)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	config, payload, idr, err := splitConfigAndFrame(nals)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	if len(config) > maxConfigBytes || len(payload) > maxAUBytes {
		http.Error(w, "codec config or access unit exceeds input limit", http.StatusRequestEntityTooLarge)
		return
	}
	i.mu.Lock()
	defer i.mu.Unlock()
	key := sourceKey{feed: feed, profile: profile}
	current := i.config[key]
	if len(config) > 0 {
		for _, nal := range nals {
			switch nal[0] & 0x1f {
			case 7:
				current.sps = append([]byte(nil), nal...)
			case 8:
				current.pps = append([]byte(nil), nal...)
			}
		}
	}
	if len(current.sps) == 0 || len(current.pps) == 0 {
		http.Error(w, "first access unit must include both SPS and PPS", http.StatusBadRequest)
		return
	}
	i.config[key] = current
	configBytes := appendAnnexB(nil, current.sps)
	configBytes = appendAnnexB(configBytes, current.pps)
	if len(configBytes) > maxConfigBytes {
		http.Error(w, "codec config exceeds input limit", http.StatusRequestEntityTooLarge)
		return
	}
	if len(payload) == 0 {
		http.Error(w, "Annex-B access unit contains no frame payload", http.StatusBadRequest)
		return
	}
	i.seq[key]++
	unit := webrtcmirror.AccessUnit{
		Feed:      feed,
		Profile:   profile,
		Sequence:  i.seq[key],
		Timestamp: time.Since(i.started),
		Config:    configBytes,
		Payload:   payload,
		Keyframe:  idr,
	}
	if err = i.broker.Publish(unit); err != nil {
		http.Error(w, "access unit rejected: "+err.Error(), http.StatusBadRequest)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusAccepted)
	_ = json.NewEncoder(w).Encode(map[string]any{"feed": feed, "profile": profile, "sequence": unit.Sequence, "idr": idr})
}

func splitConfigAndFrame(nals [][]byte) (config []byte, payload []byte, idr bool, err error) {
	var hasSPS, hasPPS, hasVCL bool
	for _, nal := range nals {
		if len(nal) == 0 {
			return nil, nil, false, errors.New("empty H.264 NAL")
		}
		typ := nal[0] & 0x1f
		switch typ {
		case 7:
			hasSPS = true
			config = appendAnnexB(config, nal)
		case 8:
			hasPPS = true
			config = appendAnnexB(config, nal)
		default:
			payload = appendAnnexB(payload, nal)
			if typ >= 1 && typ <= 5 {
				hasVCL = true
			}
			if typ == 5 {
				idr = true
			}
		}
	}
	if (hasSPS && !hasPPS) || (!hasSPS && hasPPS) {
		return nil, nil, false, errors.New("SPS and PPS must be provided together")
	}
	if !hasVCL {
		return nil, nil, false, errors.New("access unit has no VCL NAL")
	}
	return config, payload, idr, nil
}

func splitAnnexB(data []byte) ([][]byte, error) {
	if len(data) == 0 || len(data) > maxRequestBody {
		return nil, errors.New("empty or oversized Annex-B input")
	}
	first, prefix := findStartCode(data, 0)
	if first < 0 {
		return nil, errors.New("Annex-B start code required")
	}
	for _, b := range data[:first] {
		if b != 0 {
			return nil, errors.New("invalid bytes before Annex-B start code")
		}
	}
	var nals [][]byte
	for start := first; ; {
		begin := start + prefix
		next, nextPrefix := findStartCode(data, begin)
		end := len(data)
		if next >= 0 {
			end = next
		}
		for end > begin && data[end-1] == 0 {
			end--
		}
		if end <= begin {
			return nil, errors.New("empty Annex-B NAL")
		}
		nals = append(nals, append([]byte(nil), data[begin:end]...))
		if next < 0 {
			break
		}
		start, prefix = next, nextPrefix
	}
	return nals, nil
}

func findStartCode(data []byte, from int) (int, int) {
	for n := from; n+3 <= len(data); n++ {
		if n+4 <= len(data) && data[n] == 0 && data[n+1] == 0 && data[n+2] == 0 && data[n+3] == 1 {
			return n, 4
		}
		if data[n] == 0 && data[n+1] == 0 && data[n+2] == 1 {
			return n, 3
		}
	}
	return -1, 0
}

func appendAnnexB(dst, nal []byte) []byte {
	dst = append(dst, 0, 0, 0, 1)
	return append(dst, nal...)
}

func loopbackOnly(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		host, _, err := net.SplitHostPort(r.RemoteAddr)
		ip := net.ParseIP(host)
		if err != nil || ip == nil || !ip.IsLoopback() {
			http.Error(w, "development endpoint is loopback-only", http.StatusForbidden)
			return
		}
		next.ServeHTTP(w, r)
	})
}

func developmentHandler(server *webrtcmirror.Server, ingest *ingestService) http.Handler {
	mux := http.NewServeMux()
	mux.Handle("POST /dev/ingest/{feed}", ingest)
	mux.Handle("/", server.DevelopmentHandler())
	return loopbackOnly(mux)
}

func ingestCMIP(reader io.Reader, broker *webrtcmirror.Broker) error {
	for {
		envelope, err := webrtcmirror.ReadSourceEnvelope(reader)
		if errors.Is(err, io.EOF) {
			return nil
		}
		if err != nil {
			return fmt.Errorf("malformed CMIP record; stopping stdin ingest: %w", err)
		}
		if envelope.Feed == "driver" {
			return errors.New("stdin CMIP ingest rejects the Driver feed")
		}
		if err = broker.PublishEnvelope(envelope); err != nil {
			return fmt.Errorf("CMIP envelope rejected; stopping stdin ingest: %w", err)
		}
	}
}

func loopbackAddr(addr string) bool {
	host, _, err := net.SplitHostPort(addr)
	if err != nil {
		return false
	}
	ip := net.ParseIP(host)
	return ip != nil && ip.IsLoopback()
}

func main() {
	addr := flag.String("listen", "127.0.0.1:8767", "loopback address for this development-only harness")
	stdinCMIP := flag.Bool("stdin-cmip", false, "opt in to CMIP v3 records on stdin; malformed input stops the harness")
	flag.Parse()
	if !loopbackAddr(*addr) {
		log.Fatal("--listen must be a numeric loopback address")
	}
	listener, err := net.Listen("tcp", *addr)
	if err != nil {
		log.Fatal(err)
	}
	broker := webrtcmirror.NewBroker()
	server := webrtcmirror.NewServer(broker)
	ingest := newIngestService(broker)
	httpServer := &http.Server{
		Handler:           developmentHandler(server, ingest),
		ReadHeaderTimeout: 3 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      10 * time.Second,
		IdleTimeout:       20 * time.Second,
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	go func() {
		<-ctx.Done()
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		_ = httpServer.Shutdown(shutdownCtx)
		server.Close()
	}()
	if *stdinCMIP {
		go func() {
			if ingestErr := ingestCMIP(os.Stdin, broker); ingestErr != nil {
				log.Printf("stdin ingest stopped: %v", ingestErr)
				stop()
			}
		}()
	}
	fmt.Printf("development viewer: http://%s/\nHTTP ingest: POST /dev/ingest/{ui|wide|narrow} (one complete Annex-B access unit per request; no driver feed)\nCMIP stdin ingest: %t\n", *addr, *stdinCMIP)
	if err = httpServer.Serve(listener); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Fatal(err)
	}
}
