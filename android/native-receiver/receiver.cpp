#include <jni.h>
#include <rtc/rtc.hpp>
#include <chrono>
#include <condition_variable>
#include <mutex>
#include <stdexcept>
#include "access_unit_queue.hpp"

namespace {
using namespace std::chrono_literals;
struct Queue {
    std::mutex lock;
    std::condition_variable ready;
    AccessUnitQueue<rtc::binary> frames;
    bool gathering = false;
};

rtc::Configuration configuration(const std::string &bind) {
    rtc::Configuration config;
    config.bindAddress = bind;
    return config;
}

struct Receiver {
    std::shared_ptr<Queue> queue = std::make_shared<Queue>();
    rtc::PeerConnection peer;
    std::shared_ptr<rtc::Track> track;

    explicit Receiver(const std::string &bind, const std::string &profileLevelId, int payloadType)
        : peer(configuration(bind)) {
        peer.onGatheringStateChange([state = queue](auto progress) {
            if (progress != rtc::PeerConnection::GatheringState::Complete) return;
            std::lock_guard guard(state->lock);
            state->gathering = true;
            state->ready.notify_all();
        });
        peer.onStateChange([state = queue](auto status) {
            using State = rtc::PeerConnection::State;
            if (status != State::Failed && status != State::Disconnected && status != State::Closed) return;
            std::lock_guard guard(state->lock);
            state->frames.fail();
            state->ready.notify_all();
        });
        rtc::Description::Video video("0", rtc::Description::Direction::RecvOnly);
        video.addH264Codec(payloadType, "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=" + profileLevelId);
        track = peer.addTrack(video);
        track->setMediaHandler(std::make_shared<rtc::H264RtpDepacketizer>());
        track->onFrame([state = queue](rtc::binary frame, rtc::FrameInfo) {
            std::lock_guard guard(state->lock);
            state->frames.push(std::move(frame));
            state->ready.notify_all();
        });
        peer.setLocalDescription();
    }

    ~Receiver() {
        try {
            peer.resetCallbacks();
            peer.close();
        } catch (...) {
            // No Java object or pointer is captured by the native callbacks.
        }
    }
};

std::string text(JNIEnv *env, jstring value) {
    if (!value) throw std::invalid_argument("missing JNI text");
    const char *chars = env->GetStringUTFChars(value, nullptr);
    if (!chars) throw std::runtime_error("JNI text unavailable");
    auto release = [&](const char *ptr) { env->ReleaseStringUTFChars(value, ptr); };
    std::unique_ptr<const char, decltype(release)> held(chars, release);
    return std::string(held.get());
}

void failed(JNIEnv *env) {
    if (!env->ExceptionCheck()) env->ThrowNew(env->FindClass("java/io/IOException"), "WebRTC receiver failed");
}
}

extern "C" JNIEXPORT jlong JNICALL
Java_com_nemesis_viewer_diagnostic_NativeReceiver_open(JNIEnv *env, jclass, jstring bind,
                                                       jstring profileLevelId, jint payloadType) {
    try {
        auto level = text(env, profileLevelId);
        if (level != "42e01f" && level != "42e020") throw std::invalid_argument("unsupported H.264 profile-level-id");
        const int expectedPayloadType = level == "42e01f" ? 102 : 103;
        if (payloadType != expectedPayloadType) throw std::invalid_argument("H.264 payload type does not match profile-level-id");
        return reinterpret_cast<jlong>(new Receiver(text(env, bind), level, payloadType));
    }
    catch (...) { failed(env); return 0; }
}

extern "C" JNIEXPORT jstring JNICALL
Java_com_nemesis_viewer_diagnostic_NativeReceiver_offer(JNIEnv *env, jclass, jlong handle) {
    try {
        auto &receiver = *reinterpret_cast<Receiver *>(handle);
        auto state = receiver.queue;
        std::unique_lock lock(state->lock);
        if (!state->ready.wait_for(lock, 3s, [&] { return state->gathering || state->frames.failed(); })
                || state->frames.failed())
            throw std::runtime_error("ICE gathering failed");
        lock.unlock();
        auto local = receiver.peer.localDescription();
        if (!local) throw std::runtime_error("no offer");
        return env->NewStringUTF(std::string(*local).c_str());
    } catch (...) { failed(env); return nullptr; }
}

extern "C" JNIEXPORT void JNICALL
Java_com_nemesis_viewer_diagnostic_NativeReceiver_answer(JNIEnv *env, jclass, jlong handle, jstring sdp) {
    try {
        reinterpret_cast<Receiver *>(handle)->peer.setRemoteDescription(rtc::Description(text(env, sdp), "answer"));
    } catch (...) { failed(env); }
}

extern "C" JNIEXPORT jbyteArray JNICALL
Java_com_nemesis_viewer_diagnostic_NativeReceiver_poll(JNIEnv *env, jclass, jlong handle) {
    try {
        auto state = reinterpret_cast<Receiver *>(handle)->queue;
        std::unique_lock lock(state->lock);
        state->ready.wait_for(lock, 100ms, [&] { return state->frames.failed() || !state->frames.empty(); });
        if (state->frames.failed()) throw std::runtime_error("receive stream interrupted");
        if (state->frames.empty()) return nullptr;
        auto frame = state->frames.pop();
        lock.unlock();
        auto size = static_cast<jsize>(frame.size());
        auto result = env->NewByteArray(size);
        if (result) env->SetByteArrayRegion(result, 0, size, reinterpret_cast<const jbyte *>(frame.data()));
        return result;
    } catch (...) { failed(env); return nullptr; }
}

extern "C" JNIEXPORT void JNICALL
Java_com_nemesis_viewer_diagnostic_NativeReceiver_destroy(JNIEnv *, jclass, jlong handle) {
    delete reinterpret_cast<Receiver *>(handle);
}
