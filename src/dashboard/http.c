// One event loop, either standalone or on a dedicated gateway thread.
#include <pthread.h>
#include <stdatomic.h>
#include "db.h"
#include <event2/event.h>
#include <event2/http.h>
#include <event2/buffer.h>
#include <event2/bufferevent.h>
#include <event2/keyvalq_struct.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <arpa/inet.h>
#include <signal.h>
#include <fcntl.h>
#include <errno.h>

extern int wg_dashboard(const char *,uint32_t,uint16_t,unsigned *);
extern bool wg_peer(int,unsigned,uint32_t);
extern int analytics(const char *,const char *,struct evkeyvalq *,struct evbuffer *,bool);
struct session { char id[65],csrf[65]; time_t expires; int fd_scope; };
static struct session sessions[64];
static unsigned cursor;
static bool logs_enabled;
extern void dashboard_logs_close(void);
extern void dashboard_reader_close(void);
static atomic_uint_fast64_t queries,errors,elapsed_ns;

void dashboard_query_stats(uint64_t *count,uint64_t *failed,uint64_t *nanos) {
    *count=atomic_load(&queries);
    *failed=atomic_load(&errors);
    *nanos=atomic_load(&elapsed_ns);
}

static uint64_t monotonic_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC,&ts);
    return (uint64_t)ts.tv_sec*1000000000+ts.tv_nsec;
}

extern int dashboard_logs(const char *,struct evkeyvalq *,struct evbuffer *);
static const char *secret,*db,*admin,*html,*css,*js,*service;
static uint32_t address;
static uint16_t port;
static struct evhttp *http;
static struct evhttp_bound_socket *tunnel;
static unsigned index_wg;
static struct event *timer;
static char loop_host[40],vpn_host[40];
static void refresh(evutil_socket_t fd,short flags,void *arg) {
    (void)fd;(void)flags;(void)arg;
    unsigned index=index_wg;
    int listener=wg_dashboard(service,address,port,&index);
    if(index==index_wg)return;
    if(tunnel)evhttp_del_accept_socket(http,tunnel);
    tunnel=NULL;
    index_wg=0;
    if(listener>=0){
        tunnel=evhttp_accept_socket_with_handle(http,listener);
        if(tunnel)index_wg=index;
        else close(listener);
    }
}
static bool same(const char *a,const char *b,size_t n) {
    volatile unsigned diff=0;
    for(size_t i=0;i<n;i++)diff|=(unsigned char)a[i]^(unsigned char)b[i];
    return diff==0;
}
static bool random_hex(char *out) {
    unsigned char bytes[32];
    arc4random_buf(bytes,sizeof bytes);
    for(size_t i=0;i<sizeof bytes;i++)snprintf(out+i*2,3,"%02x",bytes[i]);
    return true;
}
static struct session *lookup(const char *cookies,int scope) {
    if(!cookies)return NULL;
    for(const char *p=cookies;*p;){
        p+=strspn(p," ;");size_t n=strcspn(p,";");
        if(n==68 && !memcmp(p,"llm=",4)) {
            for(unsigned i=0;i<64;i++)if(sessions[i].expires>time(NULL) && sessions[i].fd_scope==scope && same(sessions[i].id,p+4,64))return &sessions[i];
        }
        p+=n;
    }
    return NULL;
}
// Forward a single constant read-only admin request. Never accept a caller path.
static int status_json(struct evbuffer *b) {
    struct sockaddr_un addr={.sun_family=AF_UNIX};
    struct stat st;
    if(!admin || strlen(admin)>=sizeof addr.sun_path || lstat(admin,&st) || !S_ISSOCK(st.st_mode) || st.st_uid!=geteuid() || (st.st_mode&077))return 503;
    strcpy(addr.sun_path,admin);
    int fd=socket(AF_UNIX,SOCK_STREAM,0);if(fd<0)return 503;
    struct timeval timeout={.tv_usec=400000};
    setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof timeout);
    setsockopt(fd,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof timeout);
    const char request[]="GET /admin/status HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n";
    char buf[65536];size_t used=0;int status=503;
    if(connect(fd,(struct sockaddr *)&addr,sizeof addr) || write(fd,request,sizeof request-1)!=sizeof request-1)goto done;
    while(used<sizeof buf-1){ssize_t n=read(fd,buf+used,sizeof buf-1-used);if(n<0)goto done;if(!n)break;used+=n;}
    buf[used]=0;char *data=strstr(buf,"\r\n\r\n");
    if(data && !strncmp(buf,"HTTP/1.1 200",12) && data[4]=='{'){
        evbuffer_add(b,data+4,strlen(data+4));status=200;
    }
done:close(fd);return status;
}
static int login(struct evhttp_request *req,struct evbuffer *out,int scope) {
    static time_t period;static unsigned failures[2];
    time_t now=time(NULL);
    if(now>=period+60){period=now;failures[0]=failures[1]=0;}
    if(failures[scope]>=12)return 429;
    struct evbuffer *input=evhttp_request_get_input_buffer(req);
    size_t n=evbuffer_get_length(input);
    if(n!=strlen(secret) || !same((const char *)evbuffer_pullup(input,-1),secret,n)){failures[scope]++;return 401;}
    struct session *s=&sessions[cursor++%64];s->expires=0;
    if(!random_hex(s->id)||!random_hex(s->csrf))return 503;
    s->expires=now+28800;s->fd_scope=scope;
    char cookie[180];snprintf(cookie,sizeof cookie,"llm=%s; HttpOnly; SameSite=Strict; Path=/api/; Max-Age=28800",s->id);
    evhttp_add_header(evhttp_request_get_output_headers(req),"Set-Cookie",cookie);
    evbuffer_add_printf(out,"{\"session\":\"%s\"}",s->csrf);
    return 200;
}
static void handle(struct evhttp_request *req,void *arg) {
    (void)arg;
    struct evkeyvalq *in=evhttp_request_get_input_headers(req),*headers=evhttp_request_get_output_headers(req);
    struct evbuffer *out=evbuffer_new();if(!out){evhttp_send_error(req,503,NULL);return;}
    const char *type="application/json",*host=evhttp_find_header(in,"Host"),*origin=evhttp_find_header(in,"Origin");
    int code=403;
    int fd=bufferevent_getfd(evhttp_connection_get_bufferevent(evhttp_request_get_connection(req)));
    struct sockaddr_in dest,peer;socklen_t len=sizeof dest;
    if(!host || getsockname(fd,(struct sockaddr *)&dest,&len) || getpeername(fd,(struct sockaddr *)&peer,&len))goto done;
    int scope=dest.sin_addr.s_addr!=htonl(INADDR_LOOPBACK);
    if(scope){if(!tunnel || strcmp(host,vpn_host) || !wg_peer(fd,index_wg,address))goto done;}
    else if(strcmp(host,loop_host) || peer.sin_addr.s_addr!=htonl(INADDR_LOOPBACK))goto done;
    if(origin && (strncmp(origin,"http://",7) || strcmp(origin+7,host)))goto done;
    const struct evhttp_uri *uri=evhttp_request_get_evhttp_uri(req);
    const char *path=uri?evhttp_uri_get_path(uri):NULL;
    if(!path || evhttp_uri_get_host(uri))goto done;
    bool post=evhttp_request_get_command(req)==EVHTTP_REQ_POST;
    if(!post && (!strcmp(path,"/dashboard") || !strcmp(path,"/"))){type="text/html; charset=utf-8";evbuffer_add(out,html,strlen(html));code=200;goto done;}
    if(!post && !strcmp(path,"/style.css")){type="text/css";evbuffer_add(out,css,strlen(css));code=200;goto done;}
    if(!post && !strcmp(path,"/app.js")){type="text/javascript";evbuffer_add(out,js,strlen(js));code=200;goto done;}
    if(post && !strcmp(path,"/api/login")){
        const char *marker=evhttp_find_header(in,"X-LLM-Dashboard");
        if(origin && marker && !strcmp(marker,"login"))code=login(req,out,scope);
        goto done;
    }
    struct session *session=lookup(evhttp_find_header(in,"Cookie"),scope);
    const char *csrf=evhttp_find_header(in,"X-LLM-Dashboard");
    if(!session || !csrf || strlen(csrf)!=64 || !same(csrf,session->csrf,64)){code=401;goto done;}
    if(post && !strcmp(path,"/api/logout")) {
        session->expires=0;evhttp_add_header(headers,"Set-Cookie","llm=; HttpOnly; SameSite=Strict; Path=/api/; Max-Age=0");
        code=200;evbuffer_add(out,"{}",2);goto done;
    }
    if(post)goto done;
    if(!strcmp(path,"/api/system/status")){code=status_json(out);goto done;}
    bool migration=!strcmp(path,"/api/migration/status");
    if(!migration && strncmp(path,"/api/usage/",11)){code=404;goto done;}
    const char *route=migration?"migration":path+11;
    const char *query=evhttp_uri_get_query(uri);
    struct evkeyvalq params;
    if(evhttp_parse_query_str(query?query:"",&params)){code=400;goto done;}
    if(!strcmp(route,"export")) {
        const char *fmt=evhttp_find_header(&params,"format");
        bool csv=fmt && !strcmp(fmt,"csv");
        if(csv)type="text/csv; charset=utf-8";
        evhttp_add_header(headers,"Content-Disposition",csv?"attachment; filename=usage.csv":"attachment; filename=usage.json");
    }
    uint64_t started=monotonic_ns();
    if(!strcmp(route,"logs"))code=logs_enabled?dashboard_logs(db,&params,out):404;
    else code=analytics(db,route,&params,out,false);
    atomic_fetch_add(&elapsed_ns,monotonic_ns()-started);
    atomic_fetch_add(&queries,1);
    if(code>=500)atomic_fetch_add(&errors,1);
    evhttp_clear_headers(&params);
done:
    if(code!=200){evbuffer_drain(out,evbuffer_get_length(out));evbuffer_add_printf(out,"{\"status\":%d}",code);}
    evhttp_add_header(headers,"Content-Type",type);
    evhttp_add_header(headers,"Cache-Control","no-store");
    evhttp_add_header(headers,"X-Content-Type-Options","nosniff");
    evhttp_add_header(headers,"Referrer-Policy","no-referrer");
    evhttp_add_header(headers,"Content-Security-Policy","default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'");
    evhttp_add_header(headers,"Connection","close");
    evhttp_send_reply(req,code,NULL,out);evbuffer_free(out);
}
static pthread_t worker;
static int wake[2];
static struct event *stop_event;
static struct event_base *base;

// EOF wakes the loop without calling libevent from a second thread.
static void stop_loop(evutil_socket_t fd,short flags,void *arg) {
    (void)fd;(void)flags;
    event_base_loopbreak(arg);
}
static void *dispatch(void *arg) {
    if(event_base_dispatch(arg)!=0)fputs("llmproxy: dashboard loop exited unexpectedly\n",stderr);
    dashboard_reader_close();
    dashboard_logs_close();
    return NULL;
}
void dashboard_stop(void) {
    close(wake[1]);
    pthread_join(worker,NULL);
    event_free(stop_event);
    close(wake[0]);
    if(timer)event_free(timer);
    evhttp_free(http);
    event_base_free(base);
}

bool dashboard_serve(const char *path,bool logs,const char *sock,uint16_t listen_port,const char *uuid,uint32_t ip,const char *page,const char *style,const char *script,bool embedded) {
    logs_enabled=logs;db=path;admin=sock;html=page;css=style;js=script;address=ip;service=uuid;port=listen_port;
    secret=getenv("LLMPROXY_DASHBOARD_TOKEN");
    if(!secret || strlen(secret)<32 || strlen(secret)>256)return false;
    if(!embedded)signal(SIGPIPE,SIG_IGN);
    base=event_base_new();if(!base)return false;
    http=evhttp_new(base);if(!http){event_base_free(base);return false;}
    evhttp_set_max_headers_size(http,8192);evhttp_set_max_body_size(http,1024);evhttp_set_timeout(http,10);
    evhttp_set_allowed_methods(http,EVHTTP_REQ_GET|EVHTTP_REQ_POST);
    evhttp_set_gencb(http,handle,NULL);
    snprintf(loop_host,sizeof loop_host,"127.0.0.1:%u",port);
    snprintf(vpn_host,sizeof vpn_host,"%u.%u.%u.%u:%u",ip>>24,(ip>>16)&255,(ip>>8)&255,ip&255,port);
    bool ok=false;
    if(evhttp_bind_socket(http,"127.0.0.1",port))goto done;
    if(ip){
        struct timeval interval={.tv_sec=2};
        timer=event_new(base,-1,EV_PERSIST,refresh,NULL);
        if(!timer || event_add(timer,&interval))goto done;
        refresh(-1,0,NULL);
    }
    if(embedded){
        if(pipe(wake))goto done;
        stop_event=event_new(base,wake[0],EV_READ,stop_loop,base);
        if(stop_event && !event_add(stop_event,NULL) && !pthread_create(&worker,NULL,dispatch,base))return true;
        if(stop_event)event_free(stop_event);
        close(wake[0]);close(wake[1]);
        goto done;
    }
    ok=event_base_dispatch(base)==0;
    dashboard_reader_close();
    dashboard_logs_close();
done:
    if(timer)event_free(timer);
    evhttp_free(http);
    event_base_free(base);return ok;
}
