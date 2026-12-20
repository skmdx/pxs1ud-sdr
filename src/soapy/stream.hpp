// SPDX-License-Identifier: Apache-2.0 OR MIT
#pragma once
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

enum class Output { CS8, CS16, CF32 };

struct NativeTiming {
    unsigned bankSamples, frameBanks, decim, busClockMHz;
};

struct StreamPlan {
    std::string fields;
    unsigned up = 1, down = 1; // Client-side FIR, never sent to the server.
    bool dcRemove = false, iqBalance = false, spurFilter = false;
    NativeTiming timing;
};

// Control operations are serialized by Device. Only the reader and readStream
// share the sample ring. One worker consumes exactly one native request.
class RxStream {
public:
    explicit RxStream(Output output);
    ~RxStream();
    void open(const std::string &endpoint);
    void start(const StreamPlan &plan);
    void restart(const StreamPlan &plan);
    int close();
    bool connected() const { return input != nullptr; }
    double rate() const;
    int read(void *buffer, size_t count, long timeoutUs);
    const Output output;
    static constexpr size_t mtu = 16384;

private:
    void send(const std::string &command);
    int stop();
    void receive(unsigned up, unsigned down, NativeTiming timing);
    void append(const int16_t *samples, size_t count);

    FILE *input = nullptr;
    char inputBuffer[128 * 1024];
    std::thread worker;
    long long id = 0;
    mutable std::mutex mutex;
    std::condition_variable changed;
    std::vector<int16_t> ring;
    size_t head = 0, used = 0, waitTarget = 0;
    bool running = false, stopping = false, overflow = false;
    bool dcRemove = false, iqBalance = false, spurFilter = false;
    int failure = 0;
    double effectiveRate = 0;
};
