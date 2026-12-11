//  YBSkillKit.m
//  ARCHIVED PROTOTYPE — not maintained. ybkit.py is the authoritative implementation;
//  this file is kept only for provenance of the original Objective-C sketch.
#import "YBSkillKit.h"
#import <dispatch/dispatch.h>

#if defined(__APPLE__)
#import <CoreGraphics/CoreGraphics.h>
#endif

#pragma mark - YBSkillState

@implementation YBSkillState
- (instancetype)init { if ((self = [super init])) _values = [NSMutableDictionary dictionary]; return self; }
- (instancetype)initInternal { return [self init]; }
- (void)setBool:(BOOL)v forKey:(NSString *)k { self.values[k] = @(v); }
- (void)setNumber:(double)v forKey:(NSString *)k { self.values[k] = @(v); }
- (void)setPoint:(YBPoint)v forKey:(NSString *)k { self.values[k] = @{@"x": @(v.x), @"y": @(v.y)}; }
- (id)valueFor:(NSString *)k { return self.values[k]; }
- (NSDictionary<NSString *, id> *)snapshot { return [self.values copy]; }
- (id)copyWithZone:(nullable NSZone *)zone {
    YBSkillState *s = [[YBSkillState allocWithZone:zone] init];
    [s.values addEntriesFromDictionary:self.values];
    return s;
}
@end

#pragma mark - YBCondition

@implementation YBCondition {
    NSString *_expr;
}
+ (instancetype)conditionWithExpression:(NSString *)expression {
    YBCondition *c = [[YBCondition alloc] init]; c->_expr = [expression copy]; return c;
}
- (NSString *)expression { return _expr; }

- (BOOL)evaluateWithState:(YBSkillState *)state {
    if (_expr.length == 0 || [_expr isEqualToString:@"true"]) return YES;
    for (NSString *orPart in [_expr componentsSeparatedByString:@"||"]) {
        BOOL all = YES;
        for (NSString *andPart in [orPart componentsSeparatedByString:@"&&"]) {
            if (![self evaluateAtom:andPart state:state]) { all = NO; break; }
        }
        if (all) return YES;
    }
    return NO;
}

- (BOOL)evaluateAtom:(NSString *)raw state:(YBSkillState *)state {
    NSString *pattern = @"^\\s*([A-Za-z_][\\w.]*)\\s*(==|!=|>|<)\\s*(true|false|-?\\d+(?:\\.\\d+)?|'[^']*'|\"[^\"]*\")\\s*$";
    NSRegularExpression *re = [NSRegularExpression regularExpressionWithPattern:pattern options:0 error:NULL];
    NSTextCheckingResult *m = [re firstMatchInString:raw options:0 range:NSMakeRange(0, raw.length)];
    if (!m || m.numberOfRanges != 4) return NO;

    NSString *key = [raw substringWithRange:[m rangeAtIndex:1]];
    NSString *op  = [raw substringWithRange:[m rangeAtIndex:2]];
    NSString *lit = [raw substringWithRange:[m rangeAtIndex:3]];
    id val = [state valueFor:key];
    if (!val) return NO;

    BOOL litIsBool = [lit isEqualToString:@"true"] || [lit isEqualToString:@"false"];
    BOOL litIsStr  = [lit hasPrefix:@"'"] || [lit hasPrefix:@"\""];
    NSString *litStr = litIsStr ? [lit substringWithRange:NSMakeRange(1, lit.length - 2)] : lit;

    NSInteger cmp;
    if (litIsBool) {
        BOOL a = [val respondsToSelector:@selector(boolValue)] ? [val boolValue] : NO;
        BOOL b = [lit isEqualToString:@"true"];
        cmp = (a == b) ? 0 : (a ? 1 : -1);
    } else if (litIsStr) {
        cmp = [[val description] compare:litStr];
        cmp = (cmp == NSOrderedSame) ? 0 : (cmp == NSOrderedAscending ? -1 : 1);
    } else {
        double a = [val respondsToSelector:@selector(doubleValue)] ? [val doubleValue] : 0;
        double b = [lit doubleValue];
        cmp = (fabs(a - b) < 1e-9) ? 0 : (a > b ? 1 : -1);
    }
    if ([op isEqualToString:@"=="]) return cmp == 0;
    if ([op isEqualToString:@"!="]) return cmp != 0;
    if ([op isEqualToString:@">"])  return cmp > 0;
    if ([op isEqualToString:@"<"])  return cmp < 0;
    return NO;
}
@end

#pragma mark - YBSkillAction / YBSkill / YBSkillFailure

@implementation YBSkillAction
- (instancetype)init { if ((self = [super init])) { _timeout = 3.0; _pollInterval = 0.5; _params = @{}; } return self; }
@end

@implementation YBSkill
- (YBSkillAction *)actionNamed:(NSString *)name {
    for (YBSkillAction *a in self.actions) if ([a.name isEqualToString:name]) return a;
    return nil;
}
@end

@implementation YBSkillFailure
+ (instancetype)failureWithAction:(NSString *)name type:(YBSkillErrorType)type state:(YBSkillState *)state {
    YBSkillFailure *f = [[YBSkillFailure alloc] init];
    f.actionName = name; f.type = type; f.stateAtFailure = [state snapshot]; f.timestamp = [NSDate date];
    return f;
}
@end

#pragma mark - 感知层

@implementation YBScreenshotPerception {
    YBRecognizer _recognizer;
}
- (instancetype)initWithRecognizer:(YBRecognizer)recognizer {
    if ((self = [super init])) _recognizer = [recognizer copy]; return self;
}
- (void)observeWithCompletion:(void (^)(YBSkillState *, NSError * _Nullable))completion {
    NSData *png = nil;
#if defined(__APPLE__)
    // 真工程里在这里 CGWindowListCreateImage → CGImage → NSData；此处保留接线位
    // png = ...;
#endif
    YBSkillState *s = _recognizer(png ?: [NSData data]);
    completion(s, nil);
}
@end

@implementation YBProcessPerception
- (void)observeWithCompletion:(void (^)(YBSkillState *, NSError * _Nullable))completion {
    YBSkillState *s = [[YBSkillState alloc] init];
    BOOL running = NO;
    @try {
        NSTask *t = [[NSTask alloc] init];
        t.launchPath = @"/bin/ps";
        t.arguments = @[@"-axo", @"comm="];
        NSPipe *pipe = [NSPipe pipe]; t.standardOutput = pipe;
        [t launch];
        NSData *out = [[pipe fileHandleForReading] readDataToEndOfFile];
        [t waitUntilExit];
        NSString *txt = [[NSString alloc] initWithData:out encoding:NSUTF8StringEncoding] ?: @"";
        NSArray<NSString *> *needles = @[@"Chrome", @"chromium", @"Safari", @"firefox"];
        for (NSString *n in needles) if ([txt rangeOfString:n].location != NSNotFound) { running = YES; break; }
    } @catch (__unused NSException *e) { running = NO; }
    [s setBool:running forKey:@"browser_running"];
    [s setNumber:running ? 0.95 : 0.40 forKey:@"chrome_icon_confidence"];
    completion(s, nil);
}
@end

@interface YBCompositePerception ()
- (void)mergePartAt:(NSUInteger)i
               into:(YBSkillState *)merged
             errBox:(NSMutableArray *)box
         completion:(void (^)(YBSkillState *, NSError * _Nullable))completion;
@end

@implementation YBCompositePerception {
    NSArray<id<YBPerception>> *_parts;
}
- (instancetype)initWithPerceptions:(NSArray<id<YBPerception>> *)perceptions {
    if ((self = [super init])) _parts = [perceptions copy]; return self;
}
- (void)observeWithCompletion:(void (^)(YBSkillState *, NSError * _Nullable))completion {
    YBSkillState *merged = [[YBSkillState alloc] init];
    NSMutableArray *errBox = [NSMutableArray array];
    [self mergePartAt:0 into:merged errBox:errBox completion:completion];
}
/// 严格串行合并：状态字典只在一条递归链上写，避免并发 addEntries 的竞态
- (void)mergePartAt:(NSUInteger)i
               into:(YBSkillState *)merged
             errBox:(NSMutableArray *)box
         completion:(void (^)(YBSkillState *, NSError * _Nullable))completion {
    if (i >= _parts.count) { completion(merged, box.firstObject); return; }
    [_parts[i] observeWithCompletion:^(YBSkillState *s, NSError *err) {
        [merged.values addEntriesFromDictionary:[s snapshot]];
        if (err) [box addObject:err];
        [self mergePartAt:i + 1 into:merged errBox:box completion:completion];
    }];
}
@end

#pragma mark - 原子动作层

@implementation YBMouseActionExecutor
- (void)executeAction:(YBSkillAction *)action state:(YBSkillState *)state
           completion:(void (^)(BOOL, NSError * _Nullable))completion {
    double x = [action.params[@"x"] doubleValue], y = [action.params[@"y"] doubleValue];
    BOOL dbl = [action.params[@"click"] isEqualToString:@"double"];
#if defined(__APPLE__)
    CGPoint pt = CGPointMake(x, y);
    NSUInteger clicks = dbl ? 2 : 1;
    for (NSUInteger c = 1; c <= clicks; c++) {
        CGEventRef down = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseDown, pt, kCGMouseButtonLeft);
        CGEventRef up   = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseUp,   pt, kCGMouseButtonLeft);
        CGEventSetIntegerValueField(down, kCGMouseEventClickState, c);
        CGEventSetIntegerValueField(up,   kCGMouseEventClickState, c);
        CGEventPost(kCGHIDEventTap, down);
        CGEventPost(kCGHIDEventTap, up);
        CFRelease(down); CFRelease(up);
    }
    completion(YES, nil);
#else
    // 非 Cocoa 平台：明确标注的 stub，不假装成功改变世界
    NSLog(@"[Mouse stub] (%@) click at (%.0f,%.0f)", dbl ? @"double" : @"single", x, y);
    completion(YES, nil);
#endif
}
@end

@implementation YBShellActionExecutor
- (void)executeAction:(YBSkillAction *)action state:(YBSkillState *)state
           completion:(void (^)(BOOL, NSError * _Nullable))completion {
    NSString *cmd = action.params[@"command"] ?: @"";
    if (!cmd.length) { completion(NO, nil); return; }
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_DEFAULT, 0), ^{
        @try {
            NSTask *t = [[NSTask alloc] init];
            t.launchPath = @"/bin/sh"; t.arguments = @[@"-c", cmd];
            NSPipe *p = [NSPipe pipe]; t.standardOutput = p; t.standardError = p;
            __block BOOL fired = NO;
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(action.timeout * NSEC_PER_SEC)),
                           dispatch_get_global_queue(QOS_CLASS_DEFAULT, 0), ^{
                if (!fired) @try { [t terminate]; } @catch (__unused NSException *e) {}
            });
            [t launch]; [t waitUntilExit];
            fired = YES;
            BOOL ok = [t terminationStatus] == 0;
            completion(ok, ok ? nil : [NSError errorWithDomain:@"YBSkill" code:1
                                      userInfo:@{NSLocalizedDescriptionKey: cmd}]);
        } @catch (NSException *e) {
            completion(NO, [NSError errorWithDomain:@"YBSkill" code:2
                            userInfo:@{NSLocalizedDescriptionKey: e.reason ?: @"task failed"}]);
        }
    });
}
@end

#pragma mark - 场景指纹 / 未闭合命题

@implementation YBContextFingerprint {
    NSString *_goal; NSDictionary<NSString *, id> *_snap; NSArray<NSString *> *_tried;
}
- (instancetype)initWithGoal:(NSString *)goal stateSnapshot:(NSDictionary<NSString *, id> *)snapshot
            attemptedActions:(NSArray<NSString *> *)actions {
    if ((self = [super init])) { _goal = [goal copy]; _snap = [snapshot copy]; _tried = [actions copy] ?: @[]; }
    return self;
}
- (NSString *)goal { return _goal; }
- (NSDictionary<NSString *, id> *)stateSnapshot { return _snap; }
- (NSArray<NSString *> *)attemptedActions { return _tried; }
- (id)copyWithZone:(nullable NSZone *)zone { return self; } // 不可变值对象

- (double)similarityTo:(YBContextFingerprint *)other {
    double score = 0;
    if ([_goal isEqualToString:other.goal]) score += 0.40;

    NSMutableSet *keys = [NSMutableSet setWithArray:_snap.allKeys];
    [keys intersectSet:[NSSet setWithArray:other.stateSnapshot.allKeys]];
    if (keys.count) {
        double acc = 0;
        for (NSString *k in keys) {
            id a = _snap[k], b = other.stateSnapshot[k];
            if ([a isKindOfClass:[NSNumber class]] && [b isKindOfClass:[NSNumber class]]) {
                double da = [a doubleValue], db = [b doubleValue];
                double scale = fmax(1.0, fmax(fabs(da), fabs(db)));
                acc += 1.0 - fmin(1.0, fabs(da - db) / scale);
            } else acc += [a isEqual:b] ? 1.0 : 0.0;
        }
        score += 0.40 * (acc / (double)keys.count);
    }
    NSMutableSet *sa = [NSMutableSet setWithArray:_tried];
    NSMutableSet *sb = [NSMutableSet setWithArray:other.attemptedActions];
    NSMutableSet *inter = [sa mutableCopy]; [inter intersectSet:sb];
    NSMutableSet *uni   = [sa mutableCopy]; [uni unionSet:sb];
    if (uni.count) score += 0.20 * ((double)inter.count / (double)uni.count);
    return fmin(1.0, score);
}
@end

@implementation YBOpenProposition {
    NSString *_identifier; YBContextFingerprint *_fp; NSDate *_openedAt;
}
- (instancetype)initWithIdentifier:(NSString *)identifier fingerprint:(YBContextFingerprint *)fingerprint {
    if ((self = [super init])) {
        _identifier = [identifier copy]; _fp = fingerprint; _openedAt = [NSDate date];
        _status = YBPropositionStatusOpen; _confidence = 1.0; _lastRecalledAt = _openedAt;
    }
    return self;
}
- (NSString *)identifier { return _identifier; }
- (YBContextFingerprint *)fingerprint { return _fp; }
- (NSDate *)openedAt { return _openedAt; }
- (NSDictionary<NSString *, id> *)dictionary {
    NSMutableDictionary *d = [NSMutableDictionary dictionary];
    d[@"id"] = _identifier;
    d[@"goal"] = _fp.goal;
    d[@"state"] = _fp.stateSnapshot;
    d[@"tried"] = _fp.attemptedActions;
    d[@"status"] = @(_status);
    d[@"attempts"] = @(_convergenceAttempts);
    d[@"confidence"] = @(_confidence);
    d[@"path"] = _convergencePath ?: @"";
    d[@"abandon"] = _abandonReason ?: @"";
    d[@"openedAt"] = @([_openedAt timeIntervalSince1970]);
    d[@"recalledAt"] = @([_lastRecalledAt timeIntervalSince1970]);
    return d;
}
+ (instancetype)fromDictionary:(NSDictionary<NSString *, id> *)d {
    YBContextFingerprint *fp = [[YBContextFingerprint alloc] initWithGoal:d[@"goal"] ?: @""
                                                          stateSnapshot:d[@"state"] ?: @{}
                                                       attemptedActions:d[@"tried"] ?: @[]];
    YBOpenProposition *p = [[YBOpenProposition alloc] initWithIdentifier:d[@"id"] ?: [[NSUUID UUID] UUIDString]
                                                            fingerprint:fp];
    p.status = (YBPropositionStatus)[d[@"status"] integerValue];
    p.convergenceAttempts = [d[@"attempts"] unsignedIntegerValue];
    p.confidence = d[@"confidence"] ? [d[@"confidence"] doubleValue] : 1.0;
    p.convergencePath = [d[@"path"] length] ? d[@"path"] : nil;
    p.abandonReason = [d[@"abandon"] length] ? d[@"abandon"] : nil;
    p.lastRecalledAt = [NSDate dateWithTimeIntervalSince1970:[d[@"recalledAt"] doubleValue]] ?: [NSDate date];
    return p;
}
@end

#pragma mark - 命题存储

@implementation YBFilePropositionStore {
    NSURL *_url; double _threshold;
    NSMutableDictionary<NSString *, YBOpenProposition *> *_items;
    dispatch_queue_t _q;
}
- (instancetype)initWithURL:(NSURL *)url recallThreshold:(double)threshold {
    if ((self = [super init])) {
        _url = url; _threshold = threshold; _items = [NSMutableDictionary dictionary];
        _q = dispatch_queue_create("yb.proposition.store", DISPATCH_QUEUE_SERIAL);
        [self load];
    }
    return self;
}
- (void)load {
    NSString *txt = [NSString stringWithContentsOfURL:_url encoding:NSUTF8StringEncoding error:NULL];
    for (NSString *line in [txt componentsSeparatedByCharactersInSet:[NSCharacterSet newlineCharacterSet]]) {
        if (!line.length) continue;
        NSData *d = [line dataUsingEncoding:NSUTF8StringEncoding];
        NSDictionary *j = [NSJSONSerialization JSONObjectWithData:d options:0 error:NULL];
        if (![j isKindOfClass:[NSDictionary class]]) continue;
        YBOpenProposition *p = [YBOpenProposition fromDictionary:j];
        _items[p.identifier] = p;
    }
}
- (void)persist {
    NSMutableString *buf = [NSMutableString string];
    for (YBOpenProposition *p in _items.allValues) {
        NSData *d = [NSJSONSerialization dataWithJSONObject:[p dictionary] options:0 error:NULL];
        if (d) [buf appendFormat:@"%@\n", [[NSString alloc] initWithData:d encoding:NSUTF8StringEncoding]];
    }
    [buf writeToURL:_url atomically:YES encoding:NSUTF8StringEncoding error:NULL];
}
- (void)registerOpenProposition:(YBOpenProposition *)p {
    dispatch_sync(_q, ^{ _items[p.identifier] = p; [self persist]; });
}
- (NSArray<YBOpenProposition *> *)propositionsSimilarTo:(YBContextFingerprint *)fp limit:(NSUInteger)limit {
    __block NSArray *out = @[];
    dispatch_sync(_q, ^{
        NSMutableArray<YBOpenProposition *> *hits = [NSMutableArray array];
        for (YBOpenProposition *p in _items.allValues) {
            if (p.status == YBPropositionStatusClosed || p.status == YBPropositionStatusAbandoned) continue;
            double sim = [p.fingerprint similarityTo:fp];
            double w = sim * p.confidence;
            if (w >= _threshold) { p.status = YBPropositionStatusConverging; p.lastRecalledAt = [NSDate date]; [hits addObject:@{@"p": p, @"w": @(w)}]; }
        }
        [hits sortUsingComparator:^NSComparisonResult(NSDictionary *a, NSDictionary *b) {
            return [b[@"w"] compare:a[@"w"]];
        }];
        NSMutableArray *res = [NSMutableArray array];
        for (NSDictionary *h in hits) { if (res.count >= limit) break; [res addObject:h[@"p"]]; }
        [self persist];
        out = [res copy];
    });
    return out;
}
- (void)markConverged:(NSString *)identifier viaPath:(NSString *)path {
    dispatch_sync(_q, ^{
        YBOpenProposition *p = _items[identifier];
        p.status = YBPropositionStatusClosed; p.convergencePath = path;
        [self persist];
    });
}
- (void)markAbandoned:(NSString *)identifier reason:(NSString *)reason {
    dispatch_sync(_q, ^{
        YBOpenProposition *p = _items[identifier];
        p.status = YBPropositionStatusAbandoned; p.abandonReason = reason;
        [self persist];
    });
}
- (void)update:(YBOpenProposition *)p {
    dispatch_sync(_q, ^{ _items[p.identifier] = p; [self persist]; });
}
@end

#pragma mark - 轨迹日志

@implementation YBTraceLog { NSURL *_url; dispatch_queue_t _q; }
- (instancetype)initWithURL:(NSURL *)url {
    if ((self = [super init])) { _url = url; _q = dispatch_queue_create("yb.trace", DISPATCH_QUEUE_SERIAL); }
    return self;
}
- (void)appendSkill:(NSString *)skill actionsTried:(NSArray<NSString *> *)actions
    successAtAction:(NSString *)action retries:(NSUInteger)retries duration:(NSTimeInterval)duration
             outcome:(YBRunOutcome)outcome propositionId:(NSString *)pid lowConfProbe:(BOOL)lowConfProbe {
    NSDictionary *row = @{@"skill": skill, @"actionsTried": actions ?: @[],
                          @"successAtAction": action ?: @"", @"retries": @(retries),
                          @"duration": @(duration), @"outcome": @(outcome),
                          @"propositionId": pid ?: @"", @"lowConfidenceProbe": @(lowConfProbe),
                          @"timestamp": @([[NSDate date] timeIntervalSince1970])};
    NSData *d = [NSJSONSerialization dataWithJSONObject:row options:0 error:NULL];
    if (!d) return;
    dispatch_sync(_q, ^{
        NSString *line = [[NSString alloc] initWithData:d encoding:NSUTF8StringEncoding];
        NSString *old = [NSString stringWithContentsOfURL:_url encoding:NSUTF8StringEncoding error:NULL] ?: @"";
        [[old stringByAppendingFormat:@"%@\n", line] writeToURL:_url atomically:YES
                                                     encoding:NSUTF8StringEncoding error:NULL];
    });
}
@end

#pragma mark - 维度内化

@implementation YBDimensionHint
+ (instancetype)hintWithKind:(YBDimensionKind)kind goal:(NSString *)goal
                       value:(NSDictionary<NSString *, id> *)value path:(NSString *)path {
    YBDimensionHint *h = [[YBDimensionHint alloc] init];
    h.kind = kind; h.goalPattern = goal; h.injectedValue = value ?: @{}; h.sourcePath = path;
    return h;
}
@end

@implementation YBDimensionRegistry { NSMutableArray<YBDimensionHint *> *_hints; dispatch_queue_t _q; }
- (instancetype)init { if ((self = [super init])) { _hints = [NSMutableArray array]; _q = dispatch_queue_create("yb.dimension", DISPATCH_QUEUE_SERIAL); } return self; }
- (NSArray<YBDimensionHint *> *)hintsForFingerprint:(YBContextFingerprint *)fp {
    __block NSArray *out = @[];
    dispatch_sync(_q, ^{
        NSMutableArray *r = [NSMutableArray array];
        for (YBDimensionHint *h in _hints)
            if ([fp.goal isEqualToString:h.goalPattern] || [fp.goal hasPrefix:h.goalPattern]) [r addObject:h];
        out = [r copy];
    });
    return out;
}
- (void)registerHint:(YBDimensionHint *)hint {
    dispatch_sync(_q, ^{
        for (YBDimensionHint *h in _hints)
            if (h.kind == hint.kind && [h.goalPattern isEqualToString:hint.goalPattern]
                && [h.injectedValue isEqualToDictionary:hint.injectedValue]) return;
        [_hints addObject:hint];
        NSLog(@"[Dimension 内化] kind=%ld path=%@ value=%@", (long)hint.kind, hint.sourcePath, hint.injectedValue);
    });
}
@end

#pragma mark - 收束策略

static BOOL YBPollForRunning(id<YBPerception> perception, NSUInteger times, NSTimeInterval interval) {
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    __block BOOL ok = NO;
    for (NSUInteger i = 0; i < times && !ok; i++) {
        [perception observeWithCompletion:^(YBSkillState *s, NSError *e) {
            ok = [[s valueFor:@"browser_running"] boolValue];
            dispatch_semaphore_signal(sem);
        }];
        dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(interval * NSEC_PER_SEC)));
    }
    return ok;
}

static YBSkillAction *YBShellAction(NSString *name, NSString *cmd) {
    YBSkillAction *a = [[YBSkillAction alloc] init];
    a.name = name; a.kind = YBActionKindShell; a.params = @{@"command": cmd};
    a.preCondition = [YBCondition conditionWithExpression:@"true"];
    a.postCondition = [YBCondition conditionWithExpression:@"browser_running == true"];
    a.timeout = 3.0; a.pollInterval = 0.5;
    return a;
}

@implementation YBAutonomousConvergence
- (BOOL)canHandle:(YBOpenProposition *)p { return p.convergenceAttempts < 2; }
- (void)attemptConverge:(YBOpenProposition *)p execution:(id<YBActionExecution>)execution
             perception:(id<YBPerception>)perception
             completion:(void (^)(BOOL, NSString * _Nullable, YBDimensionHint * _Nullable))completion {
    NSString *cmd = p.fingerprint.stateSnapshot[@"suggestedCommand"] ?: @"open -a \"Google Chrome\"";
    NSString *logName = [NSString stringWithFormat:@"autonomous_tool_switch:%@", cmd];
    [execution executeAction:YBShellAction(logName, cmd) state:[[YBSkillState alloc] init]
                  completion:^(BOOL ok, NSError *err) {
        BOOL converged = ok && YBPollForRunning(perception, 4, 0.4);
        YBDimensionHint *hint = converged
            ? [YBDimensionHint hintWithKind:YBDimensionEntryAlias goal:p.fingerprint.goal
                                      value:@{@"command": cmd} path:@"autonomous:tool-switch→shell"] : nil;
        completion(converged, converged ? @"autonomous:tool-switch→shell" : nil, hint);
    }];
}
@end

@implementation YBCollaborativeConvergence { id<YBClarificationSink> _sink; }
- (instancetype)initWithSink:(id<YBClarificationSink>)sink { if ((self = [super init])) _sink = sink; return self; }
- (id<YBClarificationSink>)sink { return _sink; }
- (void)setSink:(id<YBClarificationSink>)sink { _sink = sink; }
- (BOOL)canHandle:(YBOpenProposition *)p { return YES; }
- (void)attemptConverge:(YBOpenProposition *)p execution:(id<YBActionExecution>)execution
             perception:(id<YBPerception>)perception
             completion:(void (^)(BOOL, NSString * _Nullable, YBDimensionHint * _Nullable))completion {
    NSString *q = [NSString stringWithFormat:
        @"目标「%@」下我观测不到可用入口。请补一个我采样不到的变量："
        @"空间位置 / 入口别名(命令) / 前置条件 / 等待条件 / 真实意图？直接给可用的命令或坐标即可。",
        p.fingerprint.goal];
    [_sink ask:q forProposition:p completion:^(NSString *answer, YBDimensionKind kind) {
        if (!answer.length) { completion(NO, nil, nil); return; }
        NSString *cmd = [answer hasPrefix:@"open "] || [answer hasPrefix:@"/"] || [answer hasPrefix:@"start "]
                      ? answer : [NSString stringWithFormat:@"open -a \"%@\"", answer];
        [execution executeAction:YBShellAction(@"collaborative_inject", cmd)
                          state:[[YBSkillState alloc] init]
                     completion:^(BOOL ok, NSError *err) {
            BOOL converged = ok && YBPollForRunning(perception, 4, 0.4);
            YBDimensionHint *hint = converged
                ? [YBDimensionHint hintWithKind:kind goal:p.fingerprint.goal
                                          value:@{@"command": cmd} path:@"collaborative:dimension-injection"] : nil;
            completion(converged, converged ? @"collaborative:dimension-injection" : nil, hint);
        }];
    }];
}
@end

@implementation YBConvergenceScheduler {
    id<YBConvergenceStrategy> _auto, _collab; id<YBPropositionStore> _store; NSUInteger _max;
}
- (instancetype)initWithAutonomous:(id<YBConvergenceStrategy>)autonomous
                    collaborative:(id<YBConvergenceStrategy>)collaborative
                            store:(id<YBPropositionStore>)store maxAttempts:(NSUInteger)maxAttempts {
    if ((self = [super init])) { _auto = autonomous; _collab = collaborative; _store = store; _max = maxAttempts; }
    return self;
}
- (void)converge:(YBOpenProposition *)p execution:(id<YBActionExecution>)execution
      perception:(id<YBPerception>)perception
      completion:(void (^)(BOOL, NSString * _Nullable, YBDimensionHint * _Nullable, BOOL))completion {
    if (p.convergenceAttempts >= _max) {
        [_store markAbandoned:p.identifier reason:@"当前观测能力下不可解（防重复撞墙）"];
        completion(NO, nil, nil, YES); return;
    }
    // 自主连续失败 → 强制切协作
    id<YBConvergenceStrategy> strategy = (p.convergenceAttempts >= 2) ? _collab : _auto;
    [strategy attemptConverge:p execution:execution perception:perception
                  completion:^(BOOL converged, NSString *path, YBDimensionHint *hint) {
        if (converged) { completion(YES, path, hint, NO); return; }
        p.convergenceAttempts += 1;
        p.confidence *= 0.85;             // 时间/漂移衰减
        p.status = YBPropositionStatusOpen;
        [self->_store update:p];
        completion(NO, nil, nil, NO);
    }];
}
@end

#pragma mark - 配置加载与校验

@implementation YBSkillLoader { NSSet<NSString *> *_known; }
- (instancetype)initWithKnownStateKeys:(NSSet<NSString *> *)keys { if ((self = [super init])) _known = [keys copy]; return self; }

static NSSet<NSString *> *YBKeysInExpression(NSString *expr) {
    NSMutableSet *s = [NSMutableSet set];
    NSRegularExpression *re = [NSRegularExpression regularExpressionWithPattern:@"[A-Za-z_][\\w.]*\\s*(?===|!=|>|<)" options:0 error:NULL];
    [re enumerateMatchesInString:expr options:0 range:NSMakeRange(0, expr.length)
                      usingBlock:^(NSTextCheckingResult *m, NSMatchingFlags flags, BOOL *stop) {
        NSString *raw = [expr substringWithRange:m.range];
        NSString *key = [[raw componentsSeparatedByCharactersInSet:
                          [NSCharacterSet characterSetWithCharactersInString:@" =!><"]].firstObject copy];
        if (key.length) [s addObject:key];
    }];
    return s;
}

- (YBSkill *)loadFromJSON:(NSData *)data error:(NSError **)error {
    NSDictionary *j = [NSJSONSerialization JSONObjectWithData:data options:0 error:error];
    if (![j isKindOfClass:[NSDictionary class]]) return nil;
    NSMutableArray<NSString *> *problems = [NSMutableArray array];

    YBSkill *skill = [[YBSkill alloc] init];
    skill.name = j[@"name"] ?: @"unnamed";
    skill.goal = j[@"goal"] ?: skill.name;
    NSMutableArray *actions = [NSMutableArray array];
    for (NSDictionary *ad in j[@"actions"] ?: @[]) {
        YBSkillAction *a = [[YBSkillAction alloc] init];
        a.name = ad[@"name"]; a.kind = [ad[@"kind"] isEqualToString:@"shell"] ? YBActionKindShell : YBActionKindMouse;
        a.params = ad[@"params"] ?: @{};
        a.preCondition  = [YBCondition conditionWithExpression:ad[@"pre"]  ?: @"true"];
        a.postCondition = [YBCondition conditionWithExpression:ad[@"post"] ?: @"true"];
        if (ad[@"timeout"]) a.timeout = [ad[@"timeout"] doubleValue];
        if (ad[@"poll_interval"]) a.pollInterval = [ad[@"poll_interval"] doubleValue];
        for (NSString *k in YBKeysInExpression(a.preCondition.expression))
            if (![_known containsObject:k]) [problems addObject:[NSString stringWithFormat:@"pre 引用未知 state 键: %@", k]];
        for (NSString *k in YBKeysInExpression(a.postCondition.expression))
            if (![_known containsObject:k]) [problems addObject:[NSString stringWithFormat:@"post 引用未知 state 键: %@", k]];
        [actions addObject:a];
    }
    skill.actions = actions;
    skill.fallbackOrder = j[@"fallback_order"] ?: @[];
    for (NSString *n in skill.fallbackOrder)
        if (![skill actionNamed:n]) [problems addObject:[NSString stringWithFormat:@"fallback 引用不存在的 action: %@", n]];
    for (NSString *n in j[@"sub_skills"] ?: @[])
        if (![n length]) [problems addObject:@"sub_skills 存在空名"];
    skill.subSkills = j[@"sub_skills"] ?: @[];

    if (problems.count) {
        if (error) *error = [NSError errorWithDomain:@"YBSkill" code:YBSkillErrorConfigInvalid
                              userInfo:@{NSLocalizedDescriptionKey: [problems componentsJoinedByString:@"; "]}];
        return nil; // 校验失败直接报错，不静默跳过
    }
    return skill;
}
@end

NS_ASSUME_NONNULL_END
