package webrtcmirror

import (
	"embed"
	"io/fs"
	"net/http"
)

//go:embed viewer.html viewer.css viewer.js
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
