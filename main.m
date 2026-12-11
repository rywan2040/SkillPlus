//  main.m
//  ARCHIVED PROTOTYPE — not maintained. Python demos are authoritative;
//  this file is kept only for provenance of the original Objective-C sketch.
//  端到端演示（对应三份材料 + 本对话）：
//   第1次  无指挥：只按原有动作模板硬试 → 全部后置断言不满足 → 挂起为未闭合命题
//   第2/3次 相似场景召回：自主换工具收束失败 → 置信度衰减
//   第4次  自主连续失败 → 强制切协作：人补一个「入口别名」变量 → 后置断言真的满足 → 收束
//   第5次  命题 Closed，但维度已内化 → 候选集里自主生出 shell 动作 → 成功
//
//  编译（macOS）：clang -fobjc-arc -framework Foundation YBSkillKit.m YBSkillExecutor.m main.m -o ybdemo
//  非 Apple 平台：CGEvent 走明确标注的 stub，逻辑链完全一致。
#import "YBSkillKit.h"
#import <dispatch/dispatch.h>

#pragma mark - 演示用的「世界」

@interface YBWorld : NSObject
@property (nonatomic, assign) BOOL browserRunning;
@end
@implementation YBWorld
@end

/// 进程/状态感知：读世界，不假装成功
@interface YBScriptedPerception : NSObject <YBPerception>
@property (nonatomic, strong) YBWorld *world;
@end
@implementation YBScriptedPerception
- (void)observeWithCompletion:(void (^)(YBSkillState *, NSError * _Nullable))completion {
    YBSkillState *s = [[YBSkillState alloc] init];
    [s setBool:self.world.browserRunning forKey:@"browser_running"];
    completion(s, nil);
}
@end

/// 只有被「允许」的命令才真的改变世界：模拟模型自己采样不到、人补了才生效的入口
@interface YBWorldShellExecutor : NSObject <YBActionExecution>
@property (nonatomic, strong) YBWorld *world;
- (void)allowCommand:(NSString *)command;
@end
@implementation YBWorldShellExecutor {
    NSMutableSet<NSString *> *_allowed;
}
- (instancetype)init { if ((self = [super init])) _allowed = [NSMutableSet set]; return self; }
- (void)allowCommand:(NSString *)command { [_allowed addObject:command]; }
- (void)executeAction:(YBSkillAction *)action state:(YBSkillState *)state
           completion:(void (^)(BOOL, NSError * _Nullable))completion {
    NSString *cmd = action.params[@"command"] ?: @"";
    NSLog(@"[World] shell → %@ %@", cmd, [_allowed containsObject:cmd] ? @"(生效)" : @"(未观测到入口，不生效)");
    if ([_allowed containsObject:cmd]) self.world.browserRunning = YES;
    completion(YES, nil);  // 命令本身执行了；是否达标由后置断言轮询判定
}
@end

/// 协作者：不是裁决，是补一个模型观测不到的变量
@interface YBDemoSink : NSObject <YBClarificationSink>
@property (nonatomic, strong) YBWorldShellExecutor *executor;
@end
@implementation YBDemoSink
- (void)ask:(NSString *)question forProposition:(YBOpenProposition *)p
 completion:(void (^)(NSString * _Nullable, YBDimensionKind))completion {
    NSLog(@"[协作收束] 问：%@", question);
    NSString *cmd = @"open -a \"Google Chrome\"";
    [self.executor allowCommand:cmd];
    completion(cmd, YBDimensionEntryAlias); // 补的是「入口别名 / 工具等价映射」这一维度
}
@end

static NSString *kDemoJSON =
@"{"
@" \"name\": \"open_browser\","
@" \"goal\": \"打开浏览器\","
@" \"actions\": ["
@"   {\"name\":\"double_click_icon\",\"kind\":\"mouse\","
@"    \"params\":{\"x\":120,\"y\":80,\"click\":\"double\"},"
@"    \"pre\":\"chrome_icon_confidence > 0.3\","
@"    \"post\":\"browser_running == true\",\"timeout\":0.8,\"poll_interval\":0.2},"
@"   {\"name\":\"shell_open_default\",\"kind\":\"shell\","
@"    \"params\":{\"command\":\"open -a Safari\"},"
@"    \"pre\":\"browser_running == false\","
@"    \"post\":\"browser_running == true\",\"timeout\":0.8,\"poll_interval\":0.2}"
@" ],"
@" \"fallback_order\": [\"double_click_icon\",\"shell_open_default\"],"
@" \"sub_skills\": []"
@"}";

static NSString *YBRead(NSString *path) {
    return [NSString stringWithContentsOfFile:path encoding:NSUTF8StringEncoding error:NULL] ?: @"(空)";
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSString *base = @"/data/workspace";
        NSString *propPath  = [base stringByAppendingPathComponent:@"propositions.ndjson"];
        NSString *tracePath = [base stringByAppendingPathComponent:@"trace.ndjson"];
        [[NSFileManager defaultManager] removeItemAtPath:propPath error:NULL];
        [[NSFileManager defaultManager] removeItemAtPath:tracePath error:NULL];

        YBWorld *world = [[YBWorld alloc] init];

        // 感知 = 进程查询 + 截图识别（B 层替代，recognizer 可换成现有 AI）
        YBScriptedPerception *proc = [[YBScriptedPerception alloc] init]; proc.world = world;
        YBScreenshotPerception *shot = [[YBScreenshotPerception alloc]
            initWithRecognizer:^YBSkillState *(NSData *png) {
                YBSkillState *s = [[YBSkillState alloc] init];
                [s setNumber:0.40 forKey:@"chrome_icon_confidence"]; // 低置信 → 幻觉探针
                [s setPoint:(YBPoint){120, 80} forKey:@"chrome_icon_anchor"];
                return s;
            }];
        YBCompositePerception *perception = [[YBCompositePerception alloc]
            initWithPerceptions:@[proc, shot]];

        YBWorldShellExecutor *shell = [[YBWorldShellExecutor alloc] init]; shell.world = world;

        YBFilePropositionStore *store = [[YBFilePropositionStore alloc]
            initWithURL:[NSURL fileURLWithPath:propPath] recallThreshold:0.50];
        YBTraceLog *trace = [[YBTraceLog alloc] initWithURL:[NSURL fileURLWithPath:tracePath]];
        YBDimensionRegistry *registry = [[YBDimensionRegistry alloc] init];

        YBDemoSink *sink = [[YBDemoSink alloc] init]; sink.executor = shell;
        YBAutonomousConvergence *autonomous = [[YBAutonomousConvergence alloc] init];
        YBCollaborativeConvergence *collab = [[YBCollaborativeConvergence alloc] initWithSink:sink];
        YBConvergenceScheduler *scheduler = [[YBConvergenceScheduler alloc]
            initWithAutonomous:autonomous collaborative:collab store:store maxAttempts:3];

        YBSkillExecutor *executor = [[YBSkillExecutor alloc]
            initWithPerception:perception execution:shell store:store
                      registry:registry convergence:scheduler trace:trace];

        NSError *err = nil;
        YBSkillLoader *loader = [[YBSkillLoader alloc]
            initWithKnownStateKeys:[NSSet setWithArray:@[@"browser_running",
                                                        @"chrome_icon_confidence",
                                                        @"chrome_icon_anchor"]]];
        YBSkill *skill = [loader loadFromJSON:[kDemoJSON dataUsingEncoding:NSUTF8StringEncoding]
                                         error:&err];
        if (!skill) { NSLog(@"配置校验失败：%@", err.localizedDescription); return 1; }

        NSArray *titles = @[@"第1次 · 无指挥（旧地图上找路）",
                            @"第2次 · 相似场景召回 → 自主收束",
                            @"第3次 · 再召回 → 自主收束（置信度衰减）",
                            @"第4次 · 自主连续失败 → 切协作补维度",
                            @"第5次 · 维度已内化 → 自主成功"];
        dispatch_semaphore_t done = dispatch_semaphore_create(0);
        __block NSUInteger i = 0;
        __block void (^next)(void);
        next = ^{
            if (i >= titles.count) { dispatch_semaphore_signal(done); return; }
            if (i == 4) world.browserRunning = NO; // 重置世界，验证是内化动作真的打开了它
            NSLog(@"\n========== %@ ==========", titles[i]);
            i += 1;
            [executor runSkill:skill completion:^(YBRunOutcome o, YBSkillFailure *f, NSString *pid) {
                NSArray<NSString *> *names = @[@"Succeeded", @"Suspended", @"Converged", @"Abandoned"];
                NSLog(@"→ outcome=%@ proposition=%@ failureType=%@",
                      names[o], pid ?: @"-", f ? @(f.type) : @"-");
                dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.15 * NSEC_PER_SEC)),
                               dispatch_get_global_queue(QOS_CLASS_DEFAULT, 0), ^{ next(); });
            }];
        };
        next();
        dispatch_semaphore_wait(done, DISPATCH_TIME_FOREVER);

        NSLog(@"\n========== 未闭合命题索引（propositions.ndjson）==========\n%@", YBRead(propPath));
        NSLog(@"\n========== 执行轨迹（trace.ndjson）==========\n%@", YBRead(tracePath));
    }
    return 0;
}
