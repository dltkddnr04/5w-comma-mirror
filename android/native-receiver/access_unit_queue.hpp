#pragma once

#include <cstddef>
#include <deque>
#include <utility>

// Caller owns serialization. Overflow invalidates the prediction chain.
template <typename Frame> class AccessUnitQueue {
public:
    static constexpr std::size_t MaxBytes = 2 * 1024 * 1024;

    void push(Frame frame) {
        if (failed_ || frame.empty()) return;
        if (frame.size() > MaxBytes || frames_.size() >= 2) {
            fail();
            return;
        }
        frames_.push_back(std::move(frame));
    }

    void fail() {
        failed_ = true;
        frames_.clear();
    }

    bool failed() const { return failed_; }
    bool empty() const { return frames_.empty(); }

    Frame pop() {
        auto frame = std::move(frames_.front());
        frames_.pop_front();
        return frame;
    }

private:
    std::deque<Frame> frames_;
    bool failed_ = false;
};
