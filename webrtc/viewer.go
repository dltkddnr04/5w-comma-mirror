package webrtcmirror

import (
	"embed"
	"io/fs"
	"net/http"
)

//go:embed viewer.html viewer.css viewer.js lan-viewer.html lan-viewer.js
var viewerAssets embed.FS

// DevelopmentHandler serves the viewer together with the loopback signaling API.
func (s *Server) DevelopmentHandler() http.Handler {
	mux := http.NewServeMux()
	mux.Handle("GET /viewer.css", http.FileServerFS(viewerAssets))
	mux.Handle("GET /viewer.js", http.FileServerFS(viewerAssets))
	mux.HandleFunc("GET /{$}", func(w http.ResponseWriter, r *http.Request) {
		data, err := fs.ReadFile(viewerAssets, "viewer.html")
		if err != nil {
			http.Error(w, "viewer unavailable", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		_, _ = w.Write(data)
	})
	mux.Handle("/", s.Handler())
	return loopbackOnly(mux)
}

// serveLANViewer exposes immutable UI assets only. The page can obtain video
// solely through the standard bearer-authenticated LAN offer endpoint.
func serveLANViewer(g *LANOfferGate, w http.ResponseWriter, r *http.Request) bool {
	var filename, contentType string
	switch r.URL.Path {
	case "/":
		filename, contentType = "lan-viewer.html", "text/html; charset=utf-8"
	case "/viewer.css":
		filename, contentType = "viewer.css", "text/css; charset=utf-8"
	case "/lan-viewer.js":
		filename, contentType = "lan-viewer.js", "text/javascript; charset=utf-8"
	default:
		return false
	}
	if r.Method != http.MethodGet {
		w.Header().Set("Allow", http.MethodGet)
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return true
	}
	if !g.privateHTTPS(r) {
		http.Error(w, "private HTTPS viewer only", http.StatusForbidden)
		return true
	}
	g.mu.Lock()
	revoked := g.revoked
	g.mu.Unlock()
	if revoked {
		http.NotFound(w, r)
		return true
	}
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; media-src blob:; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
	w.Header().Set("Referrer-Policy", "no-referrer")
	w.Header().Set("X-Frame-Options", "DENY")
	w.Header().Set("Cross-Origin-Resource-Policy", "same-origin")
	w.Header().Set("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
	data, err := fs.ReadFile(viewerAssets, filename)
	if err != nil {
		http.Error(w, "viewer unavailable", http.StatusInternalServerError)
		return true
	}
	_, _ = w.Write(data)
	return true
}
