package com.nemesis.viewer.diagnostic;

import android.graphics.SurfaceTexture;
import android.media.MediaCodec;
import android.media.MediaFormat;
import android.view.Surface;
import java.io.IOException;
import java.nio.ByteBuffer;

final class SurfaceDecoder implements DiagnosticPeer.Decoder {
    interface SizeListener { void onSize(int width, int height); }

    static final class Target {
        private final SurfaceTexture texture;
        private final Surface surface;
        private final Runnable released;
        private final SizeListener size;
        private boolean attached = true;
        private boolean inUse;

        Target(SurfaceTexture texture, Runnable released) {
            this(texture, released, (width, height) -> { });
        }

        Target(SurfaceTexture texture, Runnable released, SizeListener size) {
            this.texture = texture;
            this.released = released;
            this.size = size;
            surface = new Surface(texture);
        }

        synchronized SurfaceDecoder open(DiagnosticPeer.Attempt attempt) throws IOException {
            return open(attempt, null);
        }

        synchronized SurfaceDecoder open(DiagnosticPeer.Attempt attempt, String decoderName) throws IOException {
            if (!attached || inUse || !attempt.isActive()) {
                throw new IOException("Surface unavailable or previous codec closing");
            }
            if (decoderName != null && (decoderName.isEmpty() || decoderName.length() > 256)) {
                throw new IOException("Invalid selected AVC decoder name");
            }
            inUse = true;
            return new SurfaceDecoder(this, attempt, decoderName, decoderName == null ? 31 : 32);
        }

        synchronized boolean render(MediaCodec codec, int index, DiagnosticPeer.Attempt attempt) {
            boolean render = attached && attempt.isActive();
            codec.releaseOutputBuffer(index, render);
            return render;
        }

        synchronized void detach() {
            if (!attached) return;
            attached = false;
            if (!inUse) release();
        }

        synchronized void returned() {
            inUse = false;
            if (!attached) release();
        }

        private void release() {
            surface.release();
            texture.release();
            released.run();
        }
    }

    private final Target target;
    private final DiagnosticPeer.Attempt attempt;
    private final String decoderName;
    private final int maximumLevelIdc;
    private final AnnexBInput stream = new AnnexBInput();
    private final long originNs = System.nanoTime();
    private final MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
    private MediaCodec codec;
    private ByteBuffer[] inputs;
    private boolean started;
    private boolean closed;

    private SurfaceDecoder(Target target, DiagnosticPeer.Attempt attempt, String decoderName, int maximumLevelIdc) {
        this.target = target;
        this.attempt = attempt;
        this.decoderName = decoderName;
        this.maximumLevelIdc = maximumLevelIdc;
    }

    @Override public byte[] decode(byte[] accessUnit) throws IOException {
        if (closed) throw new IOException("Surface decoder closed");
        AnnexBInput.Frame frame = stream.accept(accessUnit, (System.nanoTime() - originNs) / 1000);
        if (frame == null) return null;
        AnnexBInput.requireDecoderLevel(frame, maximumLevelIdc);
        if (codec == null) {
            MediaFormat format = MediaFormat.createVideoFormat("video/avc", frame.width, frame.height);
            format.setByteBuffer("csd-0", ByteBuffer.wrap(frame.sps));
            format.setByteBuffer("csd-1", ByteBuffer.wrap(frame.pps));
            codec = decoderName == null ? MediaCodec.createDecoderByType("video/avc")
                    : MediaCodec.createByCodecName(decoderName);
            codec.configure(format, target.surface, null, 0);
            codec.start();
            started = true;
            inputs = codec.getInputBuffers();
            target.size.onSize(frame.width, frame.height);
        }
        int slot = codec.dequeueInputBuffer(20_000);
        if (slot < 0) throw new IOException("Decoder backpressure requires a new random access point");
        ByteBuffer input = inputs[slot];
        input.clear();
        if (frame.accessUnit.length > input.remaining()) throw new IOException("Decoder input limit");
        input.put(frame.accessUnit);
        codec.queueInputBuffer(slot, 0, frame.accessUnit.length, frame.ptsUs, 0);
        boolean rendered = false;
        for (int count = 0; count < 8; count++) {
            int output = codec.dequeueOutputBuffer(info, count == 0 ? 5000 : 0);
            if (output >= 0) {
                if (info.size > 0 && (info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) == 0) {
                    rendered |= target.render(codec, output, attempt);
                } else {
                    codec.releaseOutputBuffer(output, false);
                }
            } else if (output == MediaCodec.INFO_TRY_AGAIN_LATER) {
                break;
            }
        }
        return rendered ? new byte[]{1} : null;
    }

    @Override public void close() {
        if (closed) return;
        closed = true;
        try {
            if (codec != null) {
                try {
                    if (started) codec.stop();
                } finally {
                    codec.release();
                }
            }
        } finally {
            target.returned();
        }
    }
}
