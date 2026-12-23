#include "Recorder.hpp"

#include <fcntl.h>
#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#include <mach/mach.h>
#include <mach/mach_vm.h>
#include <pthread.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <chrono>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <filesystem>
#include <vector>

namespace rec
{
namespace
{
std::atomic<int> g_fd{-1};

struct Image
{
    uintptr_t begin, end;
    char name[56];
};
constexpr uint32_t kMaxImages = 2048;
Image g_images[kMaxImages];
std::atomic<uint32_t> g_imageCount{0};

struct Request
{
    std::atomic<uint64_t> hash;
    std::atomic<int64_t> ms;
};
constexpr uint32_t kRequests = 128;
Request g_requests[kRequests];
std::atomic<uint32_t> g_nextRequest{0};

void OnImage(const mach_header* aHeader, intptr_t)
{
    const auto* header = reinterpret_cast<const mach_header_64*>(aHeader);
    const uint32_t index = g_imageCount.load();
    if (index >= kMaxImages || header->magic != MH_MAGIC_64)
        return;
    uintptr_t size = 0;
    const auto* cursor = reinterpret_cast<const uint8_t*>(header + 1);
    for (uint32_t i = 0; i < header->ncmds; ++i)
    {
        const auto* command = reinterpret_cast<const load_command*>(cursor);
        if (command->cmd == LC_SEGMENT_64)
        {
            const auto* segment = reinterpret_cast<const segment_command_64*>(command);
            if (std::strcmp(segment->segname, "__TEXT") == 0)
                size = segment->vmsize;
        }
        cursor += command->cmdsize;
    }
    const char* path = "?";
    for (uint32_t i = 0; i < _dyld_image_count(); ++i)
    {
        if (_dyld_get_image_header(i) == aHeader)
            path = _dyld_get_image_name(i);
    }
    const char* slash = std::strrchr(path, '/');
    Image& image = g_images[index];
    image.begin = reinterpret_cast<uintptr_t>(header);
    image.end = image.begin + size;
    std::snprintf(image.name, sizeof(image.name), "%s", slash ? slash + 1 : path);
    for (char* c = image.name; *c; ++c)
    {
        if (*c == ' ')
            *c = '_'; // the report splits on spaces
    }
    g_imageCount.store(index + 1, std::memory_order_release); // dyld calls this one at a time
}
} // namespace

int64_t NowMs()
{
    return std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now().time_since_epoch())
        .count();
}

int SessionFd() { return g_fd.load(); }

bool Off(const char* aFeature)
{
    const char* value = std::getenv((std::string("MWREC_NO_") + aFeature).c_str());
    return value && std::strcmp(value, "1") == 0;
}

bool OpenSession(const std::string& aFolder)
{
    namespace fs = std::filesystem;
    std::error_code error;
    fs::create_directories(aFolder, error);
    std::vector<fs::path> old;
    for (const auto& entry : fs::directory_iterator(aFolder, error))
    {
        const std::string name = entry.path().filename().string();
        if (name.starts_with("session-") && name.ends_with(".log"))
            old.push_back(entry.path());
    }
    std::sort(old.begin(), old.end());
    for (size_t i = 0; i + 19 < old.size(); ++i)
        fs::remove(old[i], error);
    char stamp[32];
    const std::time_t now = std::time(nullptr);
    std::tm local{};
    localtime_r(&now, &local);
    std::strftime(stamp, sizeof(stamp), "%Y%m%d-%H%M%S", &local);
    const std::string path = aFolder + "/session-" + stamp + "-" + std::to_string(getpid()) + ".log";
    const int fd = open(path.c_str(), O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
    if (fd < 0)
        return false;
    g_fd = fd;
    return true;
}

void Line(const char* aFormat, ...)
{
    const int fd = g_fd.load();
    if (fd < 0)
        return;
    char buffer[1024];
    char stamp[16];
    const std::time_t now = std::time(nullptr);
    std::tm local{};
    localtime_r(&now, &local);
    std::strftime(stamp, sizeof(stamp), "%H:%M:%S", &local);
    int size = std::snprintf(buffer, sizeof(buffer), "%s ", stamp);
    va_list args;
    va_start(args, aFormat);
    size += std::vsnprintf(buffer + size, sizeof(buffer) - size - 1, aFormat, args);
    va_end(args);
    size = std::min<int>(size, sizeof(buffer) - 2);
    buffer[size++] = '\n';
    (void)!write(fd, buffer, size);
}

bool ReadMemory(uintptr_t aFrom, void* aTo, size_t aSize)
{
    mach_vm_size_t size = 0;
    return aFrom && mach_vm_read_overwrite(mach_task_self(), aFrom, aSize, reinterpret_cast<mach_vm_address_t>(aTo),
                                           &size) == KERN_SUCCESS &&
           size == aSize;
}

Text& Text::Add(const char* aText)
{
    while (*aText && size + 2 < sizeof(data))
        data[size++] = *aText++;
    return *this;
}

Text& Text::Hex(uint64_t aValue)
{
    char digits[17];
    int n = 0;
    do
        digits[n++] = "0123456789abcdef"[aValue & 15];
    while (aValue >>= 4);
    Add("0x");
    while (n && size + 2 < sizeof(data))
        data[size++] = digits[--n];
    return *this;
}

Text& Text::Dec(int64_t aValue)
{
    char digits[21];
    int n = 0;
    uint64_t value = aValue < 0 ? 0 - static_cast<uint64_t>(aValue) : static_cast<uint64_t>(aValue);
    do
        digits[n++] = static_cast<char>('0' + value % 10);
    while (value /= 10);
    if (aValue < 0)
        Add("-");
    while (n && size + 2 < sizeof(data))
        data[size++] = digits[--n];
    return *this;
}

Text& Text::Where(uintptr_t aAddress)
{
    const uint32_t count = g_imageCount.load(std::memory_order_acquire);
    for (uint32_t i = 0; i < count; ++i)
    {
        if (aAddress >= g_images[i].begin && aAddress < g_images[i].end)
            return Add(g_images[i].name).Add("+").Hex(aAddress - g_images[i].begin);
    }
    return Add("?+").Hex(aAddress);
}

void Text::Write()
{
    data[size++] = '\n';
    (void)!write(g_fd.load(), data, size);
    size = 0;
}

void WatchImages()
{
    static std::atomic<bool> s_done{false};
    if (!s_done.exchange(true))
        _dyld_register_func_for_add_image(&OnImage);
}

void NoteResource(uint64_t aHash)
{
    Request& slot = g_requests[g_nextRequest.fetch_add(1, std::memory_order_relaxed) % kRequests];
    slot.hash.store(aHash, std::memory_order_relaxed);
    slot.ms.store(NowMs(), std::memory_order_relaxed);
}

void WriteRecentResources()
{
    const uint32_t next = g_nextRequest.load();
    const uint32_t count = next < kRequests ? next : kRequests;
    const int64_t now = NowMs();
    for (uint32_t i = 1; i <= count; ++i) // newest first
    {
        const Request& slot = g_requests[(next - i) % kRequests];
        Text().Add("resource ").Hex(slot.hash.load()).Add(" ago_ms=").Dec(now - slot.ms.load()).Write();
    }
}

size_t Walk(uintptr_t aFp, uintptr_t* aOut, size_t aMax)
{
    size_t count = 0;
    uintptr_t frame[2];
    while (count < aMax && aFp && !(aFp & 7) && ReadMemory(aFp, frame, sizeof(frame)))
    {
        const uintptr_t ret = Strip(frame[1]);
        if (ret < 0x1000)
            break;
        aOut[count++] = ret;
        if (frame[0] <= aFp) // the stack grows down: a caller's frame is always higher
            break;
        aFp = frame[0];
    }
    return count;
}
} // namespace rec
