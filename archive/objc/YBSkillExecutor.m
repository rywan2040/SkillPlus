//  YBSkillExecutor.m
//  ARCHIVED PROTOTYPE — not maintained. ybkit.py is the authoritative implementation;
//  this file is kept only for provenance of the original Objective-C sketch.
//  骨架不动：前置条件 → 执行 → 轮询后置断言 → 同维度降级链
//  三处关键改动（对应本对话）：
//   1. 降级穷尽 ≠ 终态，而是 registerOpenProposition 后正常挂起退出
//   2. run 开头先按场景指纹召回未闭合命题，尝试逻辑收束（自主 / 协作）
//   3. 候选集为空才请求维度扩展；低置信候选仍执行——那是幻觉探针，不提前掐掉
#import "YBSkillKit.h"
#import <dispatch/dispatch.h>

typedef void (^YBRunCompletion)(YBRunOutcome, YBSkillFailure * _Nullable, NSString * _Nullable);

@interface YBRunCtx : NSObject
@property (nonatomic, strong) YBSkill *skill;
@property (nonatomic, strong) NSDate *start;
@property (nonatomic, copy) YBRunCompletion completion;
@property (nonatomic, strong) NSMutableArray<NSString *> *tried;
@property (nonatomic, assign) NSUInteger retries;
@property (nonatomic, assign) BOOL lowConfidenceProbe;
@end
@implementation YBRunCtx
- (instancetype)init {
    if ((self = [super init])) _tried = [NSMutableArray array];
    return self;
}
@end

@interface YBSkillExecutor ()
@property (nonatomic, copy, nullable) YBSkill * (^subSkillProvider)(NSString *name);
@end

@implementation YBSkillExecutor {
    id<YBPerception> _perception;
    id<YBActionExecution> _execution;
    id<YBPropositionStore> _store;
    YBDimensionRegistry *_registry;
    YBConvergenceScheduler *_convergence;
    YBTraceLog *_trace;
    dispatch_queue_t _q;              // 串行：所有状态读写、链路推进都在此队列
    YBSkillState *_currentState;      // 仅 _q 上访问
}
@synthesize subSkillProvider = _subSkillProvider;

- (instancetype)initWithPerception:(id<YBPerception>)perception
                         execution:(id<YBActionExecution>)execution
                             store:(id<YBPropositionStore>)store
                          registry:(YBDimensionRegistry *)registry
                       convergence:(YBConvergenceScheduler *)convergence
                             trace:(YBTraceLog *)trace {
    if ((self = [super init])) {
        _perception = perception; _execution = execution; _store = store;
        _registry = registry; _convergence = convergence; _trace = trace;
        _q = dispatch_queue_create("yb.skill.executor", DISPATCH_QUEUE_SERIAL);
        _currentState = [[YBSkillState alloc] init];
    }
    return self;
}

#pragma mark - 入口

- (void)runSkill:(YBSkill *)skill completion:(YBRunCompletion)completion {
    YBRunCtx *ctx = [[YBRunCtx alloc] init];
    ctx.skill = skill; ctx.start = [NSDate date]; ctx.completion = completion;
    dispatch_async(_q, ^{ [self _observeThen:ctx]; });
}

/// 0. 先感知一次，拿当前世界快照作为场景指纹底稿
- (void)_observeThen:(YBRunCtx *)ctx {
    [_perception observeWithCompletion:^(YBSkillState *s, NSError *err) {
        dispatch_async(self->_q, ^{
            self->_currentState = s ?: [[YBSkillState alloc] init];
            [self _recallThen:ctx];
        });
    }];
}

#pragma mark - 1. 逻辑收束入口（不是等人，是下次路过顺手解）

- (void)_recallThen:(YBRunCtx *)ctx {
    YBContextFingerprint *fp = [[YBContextFingerprint alloc]
        initWithGoal:ctx.skill.goal stateSnapshot:[_currentState snapshot] attemptedActions:@[]];
    NSArray<YBOpenProposition *> *open = [_store propositionsSimilarTo:fp limit:3];
    [self _convergeList:open index:0 ctx:ctx];
}

- (void)_convergeList:(NSArray<YBOpenProposition *> *)list
                index:(NSUInteger)i
                  ctx:(YBRunCtx *)ctx {
    if (i >= list.count) { [self _runSubSkillsThen:ctx]; return; }
    YBOpenProposition *p = list[i];
    [_convergence converge:p execution:_execution perception:_perception
                completion:^(BOOL converged, NSString *path, YBDimensionHint *hint, BOOL abandoned) {
        dispatch_async(self->_q, ^{
            if (converged) {
                [self->_store markConverged:p.identifier viaPath:path ?: @""];
                if (hint) [self->_registry registerHint:hint];   // 收束路径内化成采样维度
                [self _trace:ctx outcome:YBRunOutcomeConverged success:nil pid:p.identifier];
                ctx.completion(YBRunOutcomeConverged, nil, p.identifier);
                return;
            }
            if (abandoned) {
                [self _trace:ctx outcome:YBRunOutcomeAbandoned success:nil pid:p.identifier];
                ctx.completion(YBRunOutcomeAbandoned, nil, p.identifier);
                return;
            }
            // 本次没收敛：命题仍 Open/衰减，继续看其它相似命题，不阻塞、不找人
            [self _convergeList:list index:i + 1 ctx:ctx];
        });
    }];
}

#pragma mark - 2. 子 Skill 顺序执行（清单 6）

- (void)_runSubSkillsThen:(YBRunCtx *)ctx {
    [self _subSkillAt:0 ctx:ctx];
}
- (void)_subSkillAt:(NSUInteger)i ctx:(YBRunCtx *)ctx {
    NSArray<NSString *> *subs = ctx.skill.subSkills ?: @[];
    if (!_subSkillProvider || i >= subs.count) { [self _dimensionThen:ctx]; return; }
    YBSkill *sub = _subSkillProvider(subs[i]);
    if (!sub) { [self _subSkillAt:i + 1 ctx:ctx]; return; }
    [self runSkill:sub completion:^(YBRunOutcome o, YBSkillFailure *f, NSString *pid) {
        dispatch_async(self->_q, ^{ [self _subSkillAt:i + 1 ctx:ctx]; });
    }];
}

#pragma mark - 3. 两种选择的分叉：候选集为空才扩维度，低置信仍自主试探

- (NSArray<NSDictionary *> *)_candidatesWithState:(YBSkillState *)state ctx:(YBRunCtx *)ctx {
    YBContextFingerprint *fp = [[YBContextFingerprint alloc]
        initWithGoal:ctx.skill.goal stateSnapshot:[state snapshot] attemptedActions:@[]];
    NSArray<YBDimensionHint *> *hints = [_registry hintsForFingerprint:fp];
    NSMutableArray<NSDictionary *> *out = [NSMutableArray array];

    // 已内化的指挥维度 → 自主补出一个新候选（人补过的轴，现在自己采样）
    for (YBDimensionHint *h in hints) {
        NSString *cmd = h.injectedValue[@"command"];
        if (!cmd.length) continue;
        YBSkillAction *a = [[YBSkillAction alloc] init];
        a.name = [@"internalized:" stringByAppendingString:h.sourcePath];
        a.kind = YBActionKindShell;
        a.params = @{@"command": cmd};
        a.preCondition = [YBCondition conditionWithExpression:@"true"];
        a.postCondition = [YBCondition conditionWithExpression:@"browser_running == true"];
        a.timeout = 3.0; a.pollInterval = 0.5;
        [out addObject:@{@"action": a, @"confidence": @(0.88)}];
    }
    // 原有动作模板：无 hint 时就是「按原有的东西去尝试」，置信度低但照样执行
    for (NSString *name in ctx.skill.fallbackOrder) {
        YBSkillAction *a = [ctx.skill actionNamed:name];
        if (!a) continue;
        [out addObject:@{@"action": a, @"confidence": @(hints.count ? 0.60 : 0.55)}];
    }
    ctx.lowConfidenceProbe = (hints.count == 0);   // 幻觉即探针：主动踩边界，不提前掐掉
    [out sortUsingComparator:^NSComparisonResult(NSDictionary *x, NSDictionary *y) {
        return [y[@"confidence"] compare:x[@"confidence"]];
    }];
    return out;
}

- (void)_dimensionThen:(YBRunCtx *)ctx {
    NSArray<NSDictionary *> *candidates = [self _candidatesWithState:_currentState ctx:ctx];
    if (candidates.count == 0) {
        // 维度扩展请求：不阻塞等人，生成一条 open proposition 挂起，等相似场景召回
        [self _suspend:ctx reason:YBSkillErrorAllFallbacksExhausted];
        return;
    }
    [self _chainAt:candidates index:0 ctx:ctx];
}

#pragma mark - 4. 正常执行链 + 轮询后置断言（清单 3/4）

- (void)_chainAt:(NSArray<NSDictionary *> *)candidates
           index:(NSUInteger)i
             ctx:(YBRunCtx *)ctx {
    if (i >= candidates.count) { [self _suspend:ctx reason:YBSkillErrorAllFallbacksExhausted]; return; }

    YBSkillAction *a = candidates[i][@"action"];
    if (![a.preCondition evaluateWithState:_currentState]) {
        ctx.retries += 1;
        [self _chainAt:candidates index:i + 1 ctx:ctx];
        return;
    }
    [ctx.tried addObject:a.name];
    [_execution executeAction:a state:_currentState completion:^(BOOL ok, NSError *err) {
        dispatch_async(self->_q, ^{
            if (!ok) {
                ctx.retries += 1;
                [self _chainAt:candidates index:i + 1 ctx:ctx];
                return;
            }
            NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:a.timeout];
            [self _waitPost:a deadline:deadline completion:^(BOOL satisfied) {
                if (satisfied) {
                    [self _trace:ctx outcome:YBRunOutcomeSucceeded success:a.name pid:nil];
                    ctx.completion(YBRunOutcomeSucceeded, nil, nil);
                } else {
                    ctx.retries += 1;
                    [self _chainAt:candidates index:i + 1 ctx:ctx]; // 同维度换方案
                }
            }];
        });
    }];
}

/// 执行完不立刻断言：每 pollInterval 重新感知，直到满足或超时
- (void)_waitPost:(YBSkillAction *)a
          deadline:(NSDate *)deadline
        completion:(void (^)(BOOL satisfied))completion {
    [_perception observeWithCompletion:^(YBSkillState *s, NSError *err) {
        dispatch_async(self->_q, ^{
            self->_currentState = s ?: self->_currentState;
            if ([a.postCondition evaluateWithState:self->_currentState]) { completion(YES); return; }
            if ([[NSDate date] compare:deadline] != NSOrderedAscending) { completion(NO); return; }
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(a.pollInterval * NSEC_PER_SEC)),
                           self->_q, ^{
                [self _waitPost:a deadline:deadline completion:completion];
            });
        });
    }];
}

#pragma mark - 5. 穷尽 ≠ 终态：挂起为未闭合命题

- (void)_suspend:(YBRunCtx *)ctx reason:(YBSkillErrorType)type {
    YBContextFingerprint *fp = [[YBContextFingerprint alloc]
        initWithGoal:ctx.skill.goal
       stateSnapshot:[_currentState snapshot]
    attemptedActions:[ctx.tried copy]];
    YBOpenProposition *p = [[YBOpenProposition alloc]
        initWithIdentifier:[[NSUUID UUID] UUIDString] fingerprint:fp];
    [_store registerOpenProposition:p];

    YBSkillFailure *f = [YBSkillFailure failureWithAction:ctx.tried.lastObject ?: @"-"
                                                    type:type state:_currentState];
    [self _trace:ctx outcome:YBRunOutcomeSuspended success:nil pid:p.identifier];
    // 正常退出，不阻塞、不报错终态；命题留在 store 里等场景相似度命中
    ctx.completion(YBRunOutcomeSuspended, f, p.identifier);
}

#pragma mark - 轨迹

- (void)_trace:(YBRunCtx *)ctx
        outcome:(YBRunOutcome)outcome
        success:(nullable NSString *)action
            pid:(nullable NSString *)pid {
    [_trace appendSkill:ctx.skill.name
            actionsTried:[ctx.tried copy]
         successAtAction:action
                 retries:ctx.retries
                duration:[[NSDate date] timeIntervalSinceDate:ctx.start]
                 outcome:outcome
           propositionId:pid
           lowConfProbe:ctx.lowConfidenceProbe];
}
@end
