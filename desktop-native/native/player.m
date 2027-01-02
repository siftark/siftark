#import <AppKit/AppKit.h>
#import <Foundation/Foundation.h>
#import <WebKit/WebKit.h>
#include <arpa/inet.h>
#include <math.h>
#include <stdbool.h>
#include <stddef.h>

static BOOL ClipIsValidYouTubeId(NSString *videoId) {
    if (videoId.length != 11) {
        return NO;
    }
    for (NSUInteger i = 0; i < videoId.length; i++) {
        unichar c = [videoId characterAtIndex:i];
        BOOL ok = (c >= 'A' && c <= 'Z') ||
                  (c >= 'a' && c <= 'z') ||
                  (c >= '0' && c <= '9') ||
                  c == '-' || c == '_';
        if (!ok) {
            return NO;
        }
    }
    return YES;
}

static BOOL ClipIsIpOrLocalHost(NSString *host) {
    NSString *lower = host.lowercaseString;
    if ([lower isEqualToString:@"localhost"] ||
        [lower hasSuffix:@".localhost"] ||
        [lower hasSuffix:@".local"]) {
        return YES;
    }
    const char *cstr = [lower UTF8String];
    if (!cstr) {
        return YES;
    }
    struct in_addr v4;
    struct in6_addr v6;
    if (inet_pton(AF_INET, cstr, &v4) == 1 || inet_pton(AF_INET6, cstr, &v6) == 1) {
        return YES;
    }
    return NO;
}

static BOOL ClipIsValidEmbedHost(NSString *host) {
    if (!host || host.length == 0 || host.length > 253) {
        return NO;
    }
    if ([host rangeOfString:@"."].location == NSNotFound ||
        [host rangeOfString:@".."].location != NSNotFound) {
        return NO;
    }
    if ([host hasPrefix:@"."] || [host hasSuffix:@"."] ||
        [host hasPrefix:@"-"] || [host hasSuffix:@"-"]) {
        return NO;
    }
    for (NSUInteger i = 0; i < host.length; i++) {
        unichar c = [host characterAtIndex:i];
        BOOL ok = (c >= 'a' && c <= 'z') ||
                  (c >= '0' && c <= '9') ||
                  c == '.' || c == '-';
        if (!ok) {
            return NO;
        }
    }
    if (ClipIsIpOrLocalHost(host)) {
        return NO;
    }
    return YES;
}

static BOOL ClipIsValidEmbedPath(NSString *path) {
    if (!path || path.length == 0 || path.length > 256 || ![path hasPrefix:@"/"]) {
        return NO;
    }
    if ([path rangeOfString:@".."].location != NSNotFound) {
        return NO;
    }
    for (NSUInteger i = 0; i < path.length; i++) {
        unichar c = [path characterAtIndex:i];
        if (c <= 0x20 || c >= 0x7f || c == '\\' || c == '@' || c == '?' || c == '#') {
            return NO;
        }
    }
    return YES;
}

static BOOL ClipIsAllowedURL(NSURL *url, BOOL isMainFrame, NSArray<NSArray<NSString *> *> *extraRules) {
    if (!url) {
        return NO;
    }
    NSString *raw = url.absoluteString;
    if (!raw || raw.length == 0) {
        return NO;
    }
    if ([raw isEqualToString:@"about:blank"]) {
        return YES;
    }
    NSString *scheme = url.scheme.lowercaseString;
    if (!isMainFrame) {
        return [scheme isEqualToString:@"https"] || [scheme isEqualToString:@"about"];
    }
    if (![scheme isEqualToString:@"https"]) {
        return NO;
    }
    if ([raw rangeOfString:@"\\"].location != NSNotFound) {
        return NO;
    }
    NSCharacterSet *badChars = [NSCharacterSet characterSetWithCharactersInString:@" \t\r\n"];
    if ([raw rangeOfCharacterFromSet:badChars].location != NSNotFound) {
        return NO;
    }
    NSURLComponents *components = [NSURLComponents componentsWithURL:url resolvingAgainstBaseURL:NO];
    if (!components || components.user != nil || components.password != nil) {
        return NO;
    }
    if (components.port != nil && components.port.integerValue != 443) {
        return NO;
    }
    NSString *host = components.host.lowercaseString;
    if (!host || [host rangeOfString:@"@"].location != NSNotFound) {
        return NO;
    }
    NSString *path = components.path ?: @"";
    if ([path rangeOfString:@".."].location != NSNotFound) {
        return NO;
    }
    if ([host isEqualToString:@"www.youtube-nocookie.com"]) {
        if (![path hasPrefix:@"/embed/"]) {
            return NO;
        }
        NSString *videoId = [path substringFromIndex:[@"/embed/" length]];
        return ClipIsValidYouTubeId(videoId);
    }
    for (NSArray<NSString *> *rule in extraRules) {
        if (rule.count == 2 &&
            [host isEqualToString:rule[0]] &&
            [path isEqualToString:rule[1]]) {
            return YES;
        }
    }
    return NO;
}

@class ClipPlayerHolder;

@interface ClipPlayerView : NSView
@property(nonatomic, weak) ClipPlayerHolder *holder;
@property(nonatomic, weak) WKWebView *embeddedWebView;
@end

@interface ClipPlayerHolder : NSObject <WKNavigationDelegate, WKUIDelegate>
@property(nonatomic, strong) ClipPlayerView *view;
@property(nonatomic, strong) WKWebView *webView;
@property(nonatomic, copy) NSArray<NSArray<NSString *> *> *extraEmbedRules;
@property(nonatomic, assign) BOOL userSuspended;
@property(nonatomic, assign) BOOL viewHidden;
@property(nonatomic, assign) BOOL effectivelySuspended;
@property(nonatomic, assign) NSUInteger loadGeneration;
- (void)setViewHidden:(BOOL)hidden;
- (void)applySuspension;
@end

@implementation ClipPlayerView

- (BOOL)isFlipped {
    return YES;
}

- (void)layout {
    [super layout];
    self.embeddedWebView.frame = self.bounds;
}

- (void)viewDidHide {
    [super viewDidHide];
    [self.holder setViewHidden:YES];
}

- (void)viewDidUnhide {
    [super viewDidUnhide];
    [self.holder setViewHidden:NO];
}

@end

@implementation ClipPlayerHolder

- (void)setViewHidden:(BOOL)hidden {
    _viewHidden = hidden;
    [self applySuspension];
}

- (void)applySuspension {
    BOOL shouldSuspend = (self.userSuspended || self.viewHidden);
    BOOL wasSuspended = self.effectivelySuspended;
    self.effectivelySuspended = shouldSuspend;
    if (shouldSuspend && !wasSuspended) {
        if (@available(macOS 12.0, *)) {
            [self.webView setAllMediaPlaybackSuspended:YES completionHandler:nil];
        }
        [self.webView evaluateJavaScript:
            @"document.querySelectorAll('video,audio').forEach(function(e){try{e.pause();}catch(_){}});"
                       completionHandler:nil];
    } else if (!shouldSuspend && wasSuspended) {
        if (@available(macOS 12.0, *)) {
            [self.webView setAllMediaPlaybackSuspended:NO completionHandler:nil];
        }
    }
}

- (void)webView:(WKWebView *)webView
    decidePolicyForNavigationAction:(WKNavigationAction *)navigationAction
                    decisionHandler:(void (^)(WKNavigationActionPolicy))decisionHandler {
    (void)webView;
    BOOL isMainFrame = (navigationAction.targetFrame != nil && navigationAction.targetFrame.isMainFrame);
    if (ClipIsAllowedURL(navigationAction.request.URL, isMainFrame, self.extraEmbedRules)) {
        decisionHandler(WKNavigationActionPolicyAllow);
    } else {
        decisionHandler(WKNavigationActionPolicyCancel);
    }
}

- (WKWebView *)webView:(WKWebView *)webView
    createWebViewWithConfiguration:(WKWebViewConfiguration *)configuration
               forNavigationAction:(WKNavigationAction *)navigationAction
                    windowFeatures:(WKWindowFeatures *)windowFeatures {
    (void)webView;
    (void)configuration;
    (void)navigationAction;
    (void)windowFeatures;
    return nil;
}

@end

void *clip_player_create(void) {
    if (![NSThread isMainThread]) {
        return NULL;
    }
    ClipPlayerView *view = [[ClipPlayerView alloc] initWithFrame:NSZeroRect];
    view.wantsLayer = YES;
    view.layer.masksToBounds = YES;
    view.layer.cornerRadius = 9.0;
    view.autoresizesSubviews = YES;

    WKWebViewConfiguration *config = [[WKWebViewConfiguration alloc] init];
    config.websiteDataStore = [WKWebsiteDataStore nonPersistentDataStore];
    config.mediaTypesRequiringUserActionForPlayback = WKAudiovisualMediaTypeNone;
    config.allowsAirPlayForMediaPlayback = YES;

    WKWebView *webView = [[WKWebView alloc] initWithFrame:NSZeroRect configuration:config];
    webView.allowsBackForwardNavigationGestures = NO;
    webView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;

    ClipPlayerHolder *holder = [[ClipPlayerHolder alloc] init];
    holder.view = view;
    holder.webView = webView;
    holder.extraEmbedRules = @[];
    holder.userSuspended = NO;
    holder.viewHidden = NO;
    holder.effectivelySuspended = NO;
    holder.loadGeneration = 0;

    view.holder = holder;
    view.embeddedWebView = webView;
    webView.navigationDelegate = holder;
    webView.UIDelegate = holder;

    [view addSubview:webView];
    return (__bridge_retained void *)holder;
}

void *clip_player_ns_view(void *handle) {
    if (![NSThread isMainThread] || handle == NULL) {
        return NULL;
    }
    ClipPlayerHolder *holder = (__bridge ClipPlayerHolder *)handle;
    return (__bridge void *)holder.view;
}

void clip_player_set_embed_rules(
    void *handle,
    const char *const *hosts,
    const char *const *paths,
    size_t count
) {
    if (![NSThread isMainThread] || handle == NULL) {
        return;
    }
    ClipPlayerHolder *holder = (__bridge ClipPlayerHolder *)handle;
    if (hosts == NULL || paths == NULL || count == 0) {
        holder.extraEmbedRules = @[];
        return;
    }
    size_t capped = count > 64 ? 64 : count;
    NSMutableArray<NSArray<NSString *> *> *validated = [NSMutableArray arrayWithCapacity:capped];
    for (size_t i = 0; i < capped; i++) {
        if (hosts[i] == NULL || paths[i] == NULL) {
            continue;
        }
        NSString *host = [[NSString stringWithUTF8String:hosts[i]] lowercaseString];
        NSString *path = [NSString stringWithUTF8String:paths[i]];
        if (ClipIsValidEmbedHost(host) && ClipIsValidEmbedPath(path)) {
            [validated addObject:@[host, path]];
        }
    }
    holder.extraEmbedRules = [validated copy];
}

void clip_player_load(void *handle, const char *url_utf8) {
    if (![NSThread isMainThread] || handle == NULL || url_utf8 == NULL) {
        return;
    }
    ClipPlayerHolder *holder = (__bridge ClipPlayerHolder *)handle;
    NSString *urlString = [NSString stringWithUTF8String:url_utf8];
    if (!urlString) {
        return;
    }
    NSURL *url = [NSURL URLWithString:urlString];
    if (!ClipIsAllowedURL(url, YES, holder.extraEmbedRules)) {
        return;
    }
    holder.loadGeneration += 1;
    [holder.webView loadRequest:[NSURLRequest requestWithURL:url]];
}

void clip_player_seek_or_load(void *handle, double seconds, const char *fallback_url_utf8) {
    if (![NSThread isMainThread] || handle == NULL || fallback_url_utf8 == NULL) {
        return;
    }
    ClipPlayerHolder *holder = (__bridge ClipPlayerHolder *)handle;
    NSString *urlString = [NSString stringWithUTF8String:fallback_url_utf8];
    if (!urlString) {
        return;
    }
    NSURL *fallbackURL = [NSURL URLWithString:urlString];
    if (!ClipIsAllowedURL(fallbackURL, YES, holder.extraEmbedRules)) {
        return;
    }
    NSURL *currentURL = holder.webView.URL;
    BOOL sameEndpoint = (currentURL != nil &&
                         [currentURL.host.lowercaseString isEqualToString:fallbackURL.host.lowercaseString] &&
                         [(currentURL.path ?: @"") isEqualToString:(fallbackURL.path ?: @"")]);
    if (!isfinite(seconds) || seconds < 0.0 || holder.webView.isLoading || !sameEndpoint) {
        holder.loadGeneration += 1;
        [holder.webView loadRequest:[NSURLRequest requestWithURL:fallbackURL]];
        return;
    }
    NSString *js = [NSString stringWithFormat:
        @"(function(t){"
         "try{"
          "var mp=document.getElementById('movie_player');"
          "if(mp&&typeof mp.seekTo==='function'){"
           "mp.seekTo(t,true);"
           "if(typeof mp.playVideo==='function'){mp.playVideo();}"
           "return true;"
          "}"
          "if(window.player&&typeof window.player.seek==='function'){"
           "window.player.seek(t);"
           "if(typeof window.player.play==='function'){window.player.play();}"
           "return true;"
          "}"
          "var v=document.querySelector('video');"
          "if(!v){"
           "var frames=document.querySelectorAll('iframe');"
           "for(var i=0;i<frames.length;i++){"
            "try{"
             "var fv=frames[i].contentDocument&&frames[i].contentDocument.querySelector('video');"
             "if(fv){v=fv;break;}"
            "}catch(_){}"
           "}"
          "}"
          "if(v&&v.readyState>=1){"
           "v.currentTime=t;"
           "if(v.paused){var p=v.play();if(p&&p.catch){p.catch(function(){});}}"
           "return true;"
          "}"
          "var ytFrame=document.querySelector('iframe[src*=\"youtube\"]');"
          "if(ytFrame&&ytFrame.contentWindow){"
           "ytFrame.contentWindow.postMessage(JSON.stringify({event:'command',func:'seekTo',args:[t,true]}),'*');"
           "ytFrame.contentWindow.postMessage(JSON.stringify({event:'command',func:'playVideo',args:[]}),'*');"
           "return true;"
          "}"
         "}catch(_){}"
         "return false;"
        "})(%.3f);",
        seconds];
    __weak ClipPlayerHolder *weakHolder = holder;
    holder.loadGeneration += 1;
    NSUInteger gen = holder.loadGeneration;
    [holder.webView evaluateJavaScript:js completionHandler:^(id result, NSError *error) {
        ClipPlayerHolder *strong = weakHolder;
        if (!strong || strong.loadGeneration != gen) {
            return;
        }
        BOOL ok = (!error && [result isKindOfClass:[NSNumber class]] && [(NSNumber *)result boolValue]);
        if (!ok) {
            [strong.webView loadRequest:[NSURLRequest requestWithURL:fallbackURL]];
        }
    }];
}

void clip_player_set_suspended(void *handle, bool suspended) {
    if (![NSThread isMainThread] || handle == NULL) {
        return;
    }
    ClipPlayerHolder *holder = (__bridge ClipPlayerHolder *)handle;
    holder.userSuspended = suspended ? YES : NO;
    [holder applySuspension];
}

void clip_player_destroy(void *handle) {
    if (![NSThread isMainThread] || handle == NULL) {
        return;
    }
    ClipPlayerHolder *holder = CFBridgingRelease(handle);
    holder.loadGeneration += 1;
    holder.view.holder = nil;
    holder.view.embeddedWebView = nil;
    if (@available(macOS 12.0, *)) {
        [holder.webView setAllMediaPlaybackSuspended:YES completionHandler:nil];
    }
    [holder.webView stopLoading];
    holder.webView.navigationDelegate = nil;
    holder.webView.UIDelegate = nil;
    [holder.webView loadRequest:[NSURLRequest requestWithURL:[NSURL URLWithString:@"about:blank"]]];
    [holder.view removeFromSuperview];
    holder.webView = nil;
    holder.view = nil;
}
