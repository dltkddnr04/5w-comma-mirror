package com.nemesis.viewer.diagnostic;

import android.media.MediaCodec;
import android.media.MediaFormat;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.util.concurrent.TimeUnit;

final class AvcBufferDecoder {
    private static final String AVC = "video/avc";
    private static final int MAX_ACCESS_UNIT = 2 * 1024 * 1024;
    private static final long POLL_MICROS = 10_000;

    interface Input {
        // Returns an owned Annex B access unit, or null at end of stream.
        byte[] nextAccessUnit() throws IOException;
    }

    interface Output {
        // Read synchronously. MediaCodec reclaims the buffer when this call returns.
        void onFrame(MediaFormat format, ByteBuffer pixels) throws IOException;
    }

    static void decode(MediaFormat configuration, Input input, Output output) throws IOException {
        MediaCodec codec = MediaCodec.createDecoderByType(AVC);
        boolean started = false;
        try {
            codec.configure(configuration, null, null, 0);
            codec.start();
            started = true;
            drain(codec, input, output);
        } finally {
            try {
                if (started) codec.stop();
            } finally {
                codec.release();
            }
        }
    }

    private static void drain(MediaCodec codec, Input input, Output output) throws IOException {
        ByteBuffer[] inputs = codec.getInputBuffers();
        ByteBuffer[] outputs = codec.getOutputBuffers();
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        MediaFormat format = null;
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(8);
        long presentationUs = 0;
        boolean inputEnded = false;
        while (System.nanoTime() - deadline < 0) {
            if (!inputEnded) {
                int index = codec.dequeueInputBuffer(POLL_MICROS);
                if (index >= 0) {
                    byte[] unit = input.nextAccessUnit();
                    ByteBuffer target = inputs[index];
                    target.clear();
                    if (unit == null) {
                        codec.queueInputBuffer(index, 0, 0, presentationUs, MediaCodec.BUFFER_FLAG_END_OF_STREAM);
                        inputEnded = true;
                    } else {
                        if (unit.length == 0 || unit.length > MAX_ACCESS_UNIT || unit.length > target.remaining()) {
                            throw new IOException("AVC access unit exceeds decoder input bounds");
                        }
                        target.put(unit);
                        codec.queueInputBuffer(index, 0, unit.length, presentationUs, 0);
                        presentationUs += 50_000;
                    }
                }
            }
            int index = codec.dequeueOutputBuffer(info, POLL_MICROS);
            if (index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                format = codec.getOutputFormat();
            } else if (index == MediaCodec.INFO_OUTPUT_BUFFERS_CHANGED) {
                outputs = codec.getOutputBuffers();
            } else if (index >= 0) {
                boolean end = (info.flags & MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0;
                try {
                    if (info.size > 0 && (info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) == 0) {
                        ByteBuffer view = outputs[index].duplicate();
                        if (info.offset < 0 || info.size > view.capacity() - info.offset) {
                            throw new IOException("AVC output range exceeds decoder buffer");
                        }
                        view.clear();
                        view.limit(info.offset + info.size);
                        view.position(info.offset);
                        output.onFrame(format == null ? codec.getOutputFormat() : format, view.slice());
                    }
                } finally {
                    codec.releaseOutputBuffer(index, false);
                }
                if (end) return;
            }
        }
        throw new IOException("AVC decoder did not reach end of stream");
    }
}
