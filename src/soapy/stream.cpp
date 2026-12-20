// SPDX-License-Identifier: Apache-2.0 OR MIT
#include "stream.hpp"
#include "iq_unpack.h"
#include "native_wire.h"
#include <SoapySDR/Errors.h>
#include <SoapySDR/Logger.hpp>
#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cstring>
#include <stdexcept>
#include <string_view>
#include <sys/socket.h>
#include <unistd.h>

namespace {
using namespace std::chrono_literals;
constexpr auto controlTimeout = 10s;

struct Record {
    char line[4097];
    wire_header header;

    explicit Record(FILE *input)
    {
        if (!fgets(line, sizeof(line), input))
            throw std::runtime_error("native receiver disconnected or timed out");
        if (!strchr(line, '\n') || !parse_header(line, &header))
            throw std::runtime_error("invalid native header");
    }
};
}

RxStream::RxStream(Output output) : output(output), ring(16 * 1024 * 1024) {}
RxStream::~RxStream() { close(); }

void RxStream::open(const std::string &endpoint)
{
    if (connected()) throw std::logic_error("stream is already active");
    int fd = native_connect(endpoint.c_str(), nullptr);
    if (fd < 0) throw std::runtime_error("cannot connect to native I/Q endpoint");
    input = fdopen(fd, "rb");
    if (!input) {
        ::close(fd);
        throw std::runtime_error("cannot open native I/Q reader");
    }
    if (setvbuf(input, inputBuffer, _IOFBF, sizeof(inputBuffer)))
        throw std::runtime_error("cannot buffer native I/Q reader");
    Record ready(input);
    if (strcmp(ready.header.event, "ready")) throw std::runtime_error("expected native ready");
}

void RxStream::send(const std::string &command)
{
    for (size_t offset = 0; offset < command.size();) {
        ssize_t n = ::send(fileno(input), command.data() + offset, command.size() - offset, MSG_NOSIGNAL);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) throw std::runtime_error("native command write failed");
        offset += n;
    }
}

void RxStream::start(const StreamPlan &plan)
{
    std::unique_lock lock(mutex);
    used = head = 0;
    overflow = stopping = false;
    failure = 0;
    effectiveRate = 0;
    send("{\"op\":\"stream\",\"id\":" + std::to_string(++id) + "," + plan.fields + "}\n");
    dcRemove = plan.dcRemove;
    iqBalance = plan.iqBalance;
    spurFilter = plan.spurFilter;
    worker = std::thread(&RxStream::receive, this, plan.up, plan.down, plan.timing);
    running = true;
    if (!changed.wait_for(lock, controlTimeout, [this]{ return effectiveRate || !running; }) || !effectiveRate)
        throw std::runtime_error("native stream did not start");
}

int RxStream::stop()
{
    if (!worker.joinable()) return failure;
    std::unique_lock lock(mutex);
    if (running) {
        stopping = true;
        try {
            send("{\"op\":\"stop\"}\n");
        } catch (const std::exception &) {
            shutdown(fileno(input), SHUT_RDWR);
        }
        if (!changed.wait_for(lock, controlTimeout, [this]{ return !running; }))
            shutdown(fileno(input), SHUT_RDWR);
    }
    lock.unlock();
    worker.join();
    return failure;
}

void RxStream::restart(const StreamPlan &plan)
{
    if (stop()) throw std::runtime_error("native stream lost");
    try {
        start(plan);
    } catch (...) {
        // A partially written request or a late start cannot be reused.
        shutdown(fileno(input), SHUT_RDWR);
        if (worker.joinable()) worker.join();
        std::lock_guard lock(mutex);
        if (!failure) failure = SOAPY_SDR_STREAM_ERROR;
        used = 0;
        effectiveRate = 0;
        changed.notify_all();
        throw;
    }
}

int RxStream::close()
{
    if (!input) return 0;
    int status = stop();
    fclose(input);
    input = nullptr;
    std::lock_guard lock(mutex);
    failure = 0;
    effectiveRate = 0;
    overflow = false;
    used = 0;
    changed.notify_all();
    return status;
}

double RxStream::rate() const
{
    std::lock_guard lock(mutex);
    return effectiveRate;
}

void RxStream::receive(unsigned up, unsigned down, NativeTiming timing)
{
    int status = SOAPY_SDR_STREAM_ERROR;
    try {
        int format = -1;
        size_t carry = 0;
        std::array<uint8_t, 65536 + 12> payload;
        std::array<uint8_t, (65536 + 12) * 2> decoded;
        std::array<int16_t, 65536 + 12> filtered;
        decimator fir;
        iq_dc dc;
        iq_balance balance;
        std::vector<uint8_t> storage(spurFilter ? iq_spur_size() : 0);
        auto spur = reinterpret_cast<iq_spur *>(storage.data());
        if (iq_decimator_init_rational(&fir, up, down)) throw std::logic_error("invalid FIR ratio");
        for (;;) {
            Record record(input);
            const auto &h = record.header;
            std::string_view event(h.event);
            if (event == "error") {
                std::string reason = h.reason ? h.reason : "native error";
                if (!(h.cause && std::string_view(h.cause) == "preempted") &&
                    reason.find("overrun") != std::string::npos)
                    status = SOAPY_SDR_OVERFLOW;
                throw std::runtime_error(reason);
            }
            if (h.value[ID] != id) throw std::runtime_error("unexpected native request id");
            if (event == "start") {
                auto f = h.value[FORMAT], num = h.value[RATE_NUM], den = h.value[RATE_DEN];
                if (format >= 0 || f < WIRE_OFFSET_PAIRED || f > WIRE_XOR24_12BIT || num <= 0 || den <= 0)
                    throw std::runtime_error("invalid native start");
                format = int(f);
                double native = double(num) / den;
                if (spurFilter && iq_spur_init(spur, native, h.value[TUNED_HZ], timing.bankSamples,
                                               timing.frameBanks, timing.decim, timing.busClockMHz * 1e6))
                    throw std::runtime_error("invalid native spur filter parameters");
                if (dcRemove) iq_dc_init(&dc, native);
                double rate = native * up / down;
                if (iqBalance) iq_balance_init(&balance, rate);
                std::lock_guard lock(mutex);
                effectiveRate = rate;
                changed.notify_all();
            } else if (event == "data") {
                auto n = h.value[LENGTH];
                if (format < 0 || n <= 0 || n > 65536 || fread(payload.data() + carry, 1, n, input) != size_t(n))
                    throw std::runtime_error("invalid or truncated native data");
                bool wide = format == WIRE_XOR24_12BIT;
                size_t group = wide ? 12 : 4;
                size_t total = carry + n;
                carry = total % group;
                size_t bytes = total - carry;
                if (wide) unpack_xor24(payload.data(), decoded.data(), bytes);
                else unpack_paired(payload.data(), decoded.data(), bytes, format);
                size_t count = bytes / (wide ? 3 : 2);
                if (spurFilter) {
                    iq_spur_apply(spur, decoded.data(), count, wide);
                    wide = true;
                }
                if (dcRemove) iq_dc_remove(&dc, decoded.data(), count, wide);
                count = iq_to_cs16_decim(&fir, decoded.data(), filtered.data(), count, wide);
                if (iqBalance) iq_balance_cs16(&balance, filtered.data(), count);
                if (count) append(filtered.data(), count);
                memmove(payload.data(), payload.data() + bytes, carry);
            } else if (event == "terminal") {
                if (h.value[OVERRUN] > 0 || h.value[CODE] == 2) {
                    status = SOAPY_SDR_OVERFLOW;
                    throw std::runtime_error("native receiver overrun");
                }
                std::lock_guard lock(mutex);
                // The firmware can finish a requested stop with queue_full/busy.
                if (h.value[CODE] != 0 && !(stopping && (h.value[CODE] == 3 || h.value[CODE] == 5)))
                    throw std::runtime_error("native receiver failed");
            } else if (event == "end") {
                std::lock_guard lock(mutex);
                if (!stopping || carry) throw std::runtime_error("unexpected native stream end");
                status = 0;
                break;
            } else throw std::runtime_error("unexpected native event");
        }
    } catch (const std::exception &e) {
        SoapySDR::log(SOAPY_SDR_ERROR, std::string("pxs1ud: ") + e.what());
    }
    std::lock_guard lock(mutex);
    failure = status;
    running = false;
    if (status) {
        used = 0;
        overflow = status == SOAPY_SDR_OVERFLOW;
    }
    changed.notify_all();
}

void RxStream::append(const int16_t *samples, size_t count)
{
    const size_t capacity = ring.size() / 2;
    std::lock_guard lock(mutex);
    if (stopping) return;
    size_t tail = (head + used) % capacity;
    used += count;
    if (used > capacity) {
        head = (head + used - capacity) % capacity;
        used = capacity;
        overflow = true;
    }
    while (count) {
        size_t take = std::min(count, capacity - tail);
        auto dst = ring.data() + 2 * tail;
        std::copy_n(samples, 2 * take, dst);
        samples += 2 * take;
        count -= take;
        tail = 0;
    }
    if (overflow || (waitTarget && used >= waitTarget)) changed.notify_one();
}

int RxStream::read(void *buffer, size_t count, long timeoutUs)
{
    if (!count) return 0;
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::microseconds(timeoutUs);
    std::unique_lock lock(mutex);
    waitTarget = std::min(count, size_t(131072));
    changed.wait_until(lock, deadline, [this]{ return used >= waitTarget || overflow || failure; });
    waitTarget = 0;
    if (overflow) {
        overflow = false;
        return SOAPY_SDR_OVERFLOW;
    }
    if (failure) return SOAPY_SDR_STREAM_ERROR;
    if (!used) return SOAPY_SDR_TIMEOUT;
    count = std::min(count, used);
    const size_t capacity = ring.size() / 2;
    for (size_t copied = 0; copied < count;) {
        size_t take = std::min(count - copied, capacity - head);
        const auto *src = ring.data() + 2 * head;
        if (output == Output::CS16) {
            auto *dst = static_cast<int16_t *>(buffer) + 2 * copied;
            memcpy(dst, src, 2 * take * sizeof(int16_t));
        } else if (output == Output::CS8) {
            auto *dst = static_cast<uint8_t *>(buffer) + 2 * copied;
            for (size_t i = 0; i < 2 * take; ++i) dst[i] = iq_cs8(src[i], dcRemove || iqBalance || spurFilter);
        } else {
            auto *dst = static_cast<float *>(buffer) + 2 * copied;
            for (size_t i = 0; i < 2 * take; ++i) dst[i] = src[i] / 32768.0f;
        }
        copied += take;
        head = (head + take) % capacity;
    }
    used -= count;
    return int(count);
}
