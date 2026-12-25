// The optional tunnel listener is never a fallback for the loopback listener.
#include <stdbool.h>
#include <stdint.h>
#include <stdatomic.h>
#include <pthread.h>
#include <unistd.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <fcntl.h>
#include <stdio.h>

static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static atomic_uint generation;
static int listener = -1;
static unsigned bound_index;
static uint32_t local_ip;

unsigned wg_generation(void) { return atomic_load(&generation); }

int wg_snapshot(unsigned *version, unsigned *index, uint32_t *address) {
    pthread_mutex_lock(&lock);
    int fd = listener == -1 ? -1 : dup(listener);
    if (listener == -1 || fd >= 0) *version = wg_generation();
    *index = bound_index;
    *address = local_ip;
    pthread_mutex_unlock(&lock);
    return fd;
}

void wg_close(void) {
    pthread_mutex_lock(&lock);
    if (listener >= 0) {
        close(listener);
        listener = -1;
        bound_index = 0;
        atomic_fetch_add(&generation, 1);
        fprintf(stderr, "[wireguard] listener detached\n");
    }
    pthread_mutex_unlock(&lock);
}

#ifdef __APPLE__
#include <SystemConfiguration/SystemConfiguration.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <string.h>

// utun numbers change on reconnect and are also used by unrelated VPNs.
static unsigned service_index(const char *uuid, uint32_t ip) {
    CFStringRef id = CFStringCreateWithCString(NULL, uuid, kCFStringEncodingASCII);
    if (!id) return 0;
    CFStringRef key = CFStringCreateWithFormat(NULL, NULL, CFSTR("Setup:/Network/Service/%@/Interface"), id);
    CFDictionaryRef info = key ? SCDynamicStoreCopyValue(NULL, key) : NULL;
    if (key) CFRelease(key);
    CFTypeRef subtype = info && CFGetTypeID(info) == CFDictionaryGetTypeID() ? CFDictionaryGetValue(info, CFSTR("SubType")) : NULL;
    SCNetworkConnectionRef vpn = subtype && CFEqual(subtype, CFSTR("com.wireguard.macos")) ?
        SCNetworkConnectionCreateWithServiceID(NULL, id, NULL, NULL) : NULL;
    if (info) CFRelease(info);
    CFRelease(id);
    if (!vpn) return 0;
    CFDictionaryRef status = SCNetworkConnectionGetStatus(vpn) == kSCNetworkConnectionConnected ?
        SCNetworkConnectionCopyExtendedStatus(vpn) : NULL;
    CFRelease(vpn);
    if (!status) return 0;
    CFDictionaryRef ipv4 = CFDictionaryGetValue(status, CFSTR("IPv4"));
    CFStringRef iface = ipv4 && CFGetTypeID(ipv4) == CFDictionaryGetTypeID() ? CFDictionaryGetValue(ipv4, CFSTR("InterfaceName")) : NULL;
    char name[IF_NAMESIZE];
    bool valid = iface && CFGetTypeID(iface) == CFStringGetTypeID() &&
        CFStringGetCString(iface, name, sizeof name, kCFStringEncodingASCII) && !strncmp(name, "utun", 4);
    CFRelease(status);
    struct ifaddrs *list;
    if (!valid || getifaddrs(&list)) return 0;
    unsigned index = 0;
    for (struct ifaddrs *p = list; p; p = p->ifa_next) {
        if (!p->ifa_addr || p->ifa_addr->sa_family != AF_INET || !p->ifa_netmask || strcmp(p->ifa_name, name)) continue;
        if ((p->ifa_flags & (IFF_UP | IFF_POINTOPOINT)) != (IFF_UP | IFF_POINTOPOINT)) continue;
        if (((struct sockaddr_in *)p->ifa_addr)->sin_addr.s_addr == htonl(ip) &&
            ((struct sockaddr_in *)p->ifa_netmask)->sin_addr.s_addr == htonl(0xffffff00u)) index = if_nametoindex(name);
    }
    freeifaddrs(list);
    return index;
}

static int bind_tunnel(unsigned index, uint32_t address, uint16_t port) {
    struct sockaddr_in addr = {.sin_family = AF_INET, .sin_port = htons(port), .sin_addr.s_addr = htonl(address)};
    int fd = socket(AF_INET, SOCK_STREAM, 0), reuse = 1;
    if (fd < 0) return -1;
    if (setsockopt(fd, IPPROTO_IP, IP_BOUND_IF, &index, sizeof index) ||
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof reuse) ||
        bind(fd, (struct sockaddr *)&addr, sizeof addr) || fcntl(fd, F_SETFL, O_NONBLOCK) || listen(fd, 256)) {
        close(fd);
        return -1;
    }
    return fd;
}

// libevent owns the dashboard fd; never publish it to inference workers.
int wg_dashboard(const char *uuid, uint32_t address, uint16_t port, unsigned *current) {
    unsigned index = service_index(uuid, address);
    if (index == *current) return -1;
    *current = index;
    return index ? bind_tunnel(index, address, port) : -1;
}

void wg_refresh(const char *uuid, uint32_t address, uint16_t port) {
    unsigned index = service_index(uuid, address);
    if (index == bound_index) return;
    wg_close();
    if (!index) return;
    int fd = bind_tunnel(index, address, port);
    if (fd < 0) return;
    pthread_mutex_lock(&lock);
    listener = fd;
    bound_index = index;
    local_ip = address;
    atomic_fetch_add(&generation, 1);
    pthread_mutex_unlock(&lock);
    fprintf(stderr, "[wireguard] listener attached\n");
}

bool wg_peer(int fd, unsigned index, uint32_t address) {
    struct sockaddr_in peer;
    socklen_t len = sizeof peer;
    if (getpeername(fd, (struct sockaddr *)&peer, &len) || peer.sin_family != AF_INET) return false;
    uint32_t ip = ntohl(peer.sin_addr.s_addr);
    if (((ip ^ address) >> 8) || !(ip & 255) || (ip & 255) == 255) return false;
    unsigned scoped = 0;
    len = sizeof scoped;
    return index && !getsockopt(fd, IPPROTO_IP, IP_BOUND_IF, &scoped, &len) && scoped == index;
}
#else
int wg_dashboard(const char *uuid, uint32_t address, uint16_t port, unsigned *current) {
    (void)uuid; (void)address; (void)port; *current = 0; return -1;
}
void wg_refresh(const char *uuid, uint32_t address, uint16_t port) { (void)uuid; (void)address; (void)port; }
bool wg_peer(int fd, unsigned index, uint32_t address) { (void)fd; (void)index; (void)address; return false; }
#endif
