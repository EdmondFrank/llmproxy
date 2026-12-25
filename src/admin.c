// Owner-only local management channel. Never share the inference listener.
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>

#ifdef __APPLE__
#include <mach/mach.h>
#endif

// Current RSS, not the high-water value returned by getrusage.
uint64_t process_resident_bytes(void) {
#ifdef __APPLE__
    mach_task_basic_info_data_t info;
    mach_msg_type_number_t count=MACH_TASK_BASIC_INFO_COUNT;
    if(task_info(mach_task_self(),MACH_TASK_BASIC_INFO,(task_info_t)&info,&count)==KERN_SUCCESS)
        return info.resident_size;
#elif defined(__linux__)
    FILE *f=fopen("/proc/self/statm","r");
    if(f){
        unsigned long long pages;
        int ok=fscanf(f,"%*s %llu",&pages);
        fclose(f);
        long size=sysconf(_SC_PAGESIZE);
        if(ok==1 && size>0)return pages*(uint64_t)size;
    }
#endif
    return 0;
}

extern uint64_t cache_now(void);
static int server=-1, peer=-1;
static const char *filename;
static uint64_t deadline;
static char request[4096];
static size_t used, offset, length;
static char *response;

int admin_open(const char *path) {
    struct sockaddr_un addr={.sun_family=AF_UNIX};
    struct stat st;
    if (!path || path[0]!='/' || strlen(path)>=sizeof addr.sun_path) return -1;
    strcpy(addr.sun_path,path);
    *strrchr(addr.sun_path,'/')=0;
    if (lstat(addr.sun_path,&st) || !S_ISDIR(st.st_mode) || st.st_uid!=geteuid() || (st.st_mode&077)) return -1;
    strcpy(addr.sun_path,path);
    server=socket(AF_UNIX,SOCK_STREAM,0);
    if (server<0 || bind(server,(struct sockaddr *)&addr,sizeof addr)) return -1;
    if (chmod(path,0600) || fcntl(server,F_SETFL,O_NONBLOCK) || listen(server,8)) {
        unlink(path); close(server); return -1;
    }
    filename=path;
    return 0;
}
static void disconnect_peer(void) {
    if (peer>=0) close(peer);
    free(response); response=NULL;
    peer=-1; used=offset=length=0;
}
void admin_close(void) {
    disconnect_peer();
    if (server>=0) close(server);
    if (filename) unlink(filename);
}
static void flush_reply(void) {
    ssize_t n=write(peer,response+offset,length-offset);
    if (n<0 && (errno==EINTR || errno==EAGAIN)) return;
    if (n<=0 || (offset+=(size_t)n)==length) disconnect_peer();
}
void admin_reply(int status,const char *type,const char *data,size_t len) {
    response=malloc(192+len);
    if (!response) { disconnect_peer(); return; }
    length=snprintf(response,192,"HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %zu\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n",status,status==200?"OK":"Error",type,len);
    memcpy(response+length,data,len);
    length+=len;
    flush_reply();
}
// One bounded operation per tick, including partial requests and slow readers.
const char *admin_poll(void) {
    if (server<0) return NULL;
    if (peer>=0 && cache_now()>=deadline) disconnect_peer();
    if (peer<0) {
        peer=accept(server,NULL,NULL);
        if (peer<0) return NULL;
        if (fcntl(peer,F_SETFL,O_NONBLOCK)) { disconnect_peer(); return NULL; }
        deadline=cache_now()+3000;
    }
    if (response) { flush_reply(); return NULL; }
    ssize_t n=read(peer,request+used,sizeof request-used-1);
    if (n<0 && (errno==EINTR || errno==EAGAIN)) return NULL;
    if (n<=0 || memchr(request+used,0,(size_t)n)) {disconnect_peer();return NULL;}
    used+=n;request[used]=0;
    if (!strstr(request,"\r\n\r\n")) return NULL;
    char *end=strstr(request,"\r\n");
    *end=0;
    return request;
}
