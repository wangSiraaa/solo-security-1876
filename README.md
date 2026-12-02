# fwstack — 完全离线的固件栈检查与装板工具

纯 Python 标准库实现，无任何外部依赖、无网络访问。装板员拿到的是一份可在本地
解释器回放的 JSON 配置；未获保证的程序/板卡组合会被明确指出具体缺口，且无法交付。

## 它解决什么问题

一份采样固件包含：

- **普通调用**：每个函数有独立栈帧 `frame`（字节）和自身执行时间 `work`（微秒）；
- **两种互斥运行模式**：模式专用函数只能从本模式入口到达；
- **高低两级中断**：只在 `region` 标记区间或 `irq on` 之后开放，高级可打断低级
  形成嵌套，调用者被打断时原帧保留；
- 板卡列出 **RAM 总量、保留区、采样周期、两级最晚响应时间**。

工具回答：**这份固件能安全装进哪块小板？用哪种栈接法？响应时间还兑不兑现？**

## 两种栈接法（模拟板都支持，配置里二选一）

| 接法 | 峰值构成 | 等待 | 内存代价 |
|---|---|---|---|
| `shared` 共享栈 | 最深前台帧 + 嵌套中断链 | 中断可在可证明的短封闭区间内被推迟 | 只需一段连续栈 |
| `isolated` 隔离栈 | 前台栈与中断栈分区，各自独立峰值 | 中断少等待，嵌套返回走独立栈 | 从固定内存切两个区，受保留区碎片约束 |

内存放置采用穷举搜索（栈区数 ≤ 2），能区分两种失败：
**总容量不足** 与 **总量够但被保留区切成碎片、没有足够大的连续块**。

## 静态分析给出的承诺

- 每个模式的前台栈峰值、前台执行时间、最长封闭区间 `W_L`；
- 每级中断处理峰值、高打断低的嵌套峰值、处理时间 `C_L`；
- 最坏响应上界：
  `R_L = W_L + Σ(更高优先级到达数 × 其处理时间) + C_L`
  （低级要计入高级在本周期内的全部到达，嵌套中断据此计入）；
- 每周期最少占用 ≤ 采样周期；
- 两种栈接法各自需要的总栈量与在空闲块中的具体放置地址。

静态峰值是**安全上界**；本地回放给出某条具体事件列的实测峰值，实测永远不超过上界。

## 目录

```
fwstack/            库代码（model/parser/analyzer/deliver/interpreter/handover/cli）
examples/
  programs/         三份固件描述：基线 / 仅移动开放点的推迟版 / 宽区间版
  boards/           板卡描述：NANO、NANO_P（外设预留）、NANO_F（纯碎片）、MID（紧响应）
  events_baseline.json  短事件列
  handover/         告警交班簿的六个教学场景
  demo.py           四幕端到端演示
tests/              32 个单元测试
```

## 快速上手

```bash
# 静态分析（不绑板卡也可，只算栈与响应）
python3 -m fwstack.cli analyze examples/programs/sampler.fw \
    examples/boards/boards.fwboard:NANO

# 交付可回放配置（二选一栈接法）；有缺口时退出码 2 且不写文件
python3 -m fwstack.cli deliver examples/programs/sampler.fw \
    examples/boards/boards.fwboard:NANO --stack-model shared --out build/cfg.json

# 校验指纹：程序或板卡源文件一旦改动（含只移动开放中断点），旧配置立即失效
python3 -m fwstack.cli check build/cfg.json

# 本地解释器回放短事件列，取回采样记录
python3 -m fwstack.cli replay build/cfg.json examples/events_baseline.json --mode SAMPLE

# 接上告警交班簿：回放教学事件，判根告警、开复核案、留候办/空班证据
python3 -m fwstack.cli handover build/nano_sampler_shared.json \
    examples/handover/separate_round_two_cases.json --base-dir .

# 一键四幕演示
python3 examples/demo.py

# 测试
python3 -m unittest discover -s tests
```

## 告警交班簿（幕四）

把板机回放器的**真实完成历史**接成“告警回执 → 根告警 → 复核派单”。全部使用教学
事件，规则如下：

- **真实完成才出回执**：回放里只有 `served` 且 `started/finished` 俱全的事件生成
  回执。`queued`（排队中断）与被标为 `preview` 的预览一律不算完成。
- **发生时刻入账**：回执的 `reported_at` 只记补报时间；排序、分轮、选根一律用
  `occurred_at`（真实完成时刻）。旧回执晚报不会改变它应属的轮次。
- **根告警与重寄**：同一 (设备, 场次) 同一轮内，按发生时刻最早的第一个有效回执
  是该轮根告警，其余都是重寄。`classify(a, b)` 按原回放直接回答“重寄 / 实质另开”。
- **重新开始凭联**：课程认可的 `RestartVoucher` 生效之后，才允许形成下一轮根告警。
- **复核经理**：持当班人、每轮复核时间窗、本班认可的告警种类、现在还空的岗位。
  只有具名人在该窗当班、岗位有空档、且此前未派过时，才真实开一单。
- **同岗受限**：后轮可候办，但绝不与已开案合并；能输出空班证据。
- **另开复核席**：须同時满足经理另定的岗位/资格要求与该岗位的实际空档。
- **补正**：更迟到的旧告警若落在同轮且尚未开单，就订正候办；已派案只按同轮资料
  订正根信息，保留原责任人及审计线索，不另占岗。
- **预留暂配证**：根回执送迟时经理可提前为具名人占空座；收齐该轮真实根回执并
  核完轮次后才转正。分配券若错过实际轮次，自动撤销其占用。

例如 `separate_round_two_cases.json`：第二个高一级任务在凭联生效后才完成，且两届
都有空人员，于是各开一单；`second_shift_empty.json` 沿用同一回放、只让第二班没有
合格人，则只开一单并留空班证据；重投首轮原事件回条会找回原案，不新占岗位。

## 三幕演示对应关系

1. **正常入口装入并回放**：基线固件在 NANO 上两种接法都达标，交付共享栈配置，
   提交短事件列，取回每个事件的到达/启动/完成/延迟/响应与实测栈峰值。
2. **只移动开放中断点**：`sampler_late.fw` 的函数帧与 `work` 全部不变，仅把开放
   区间后移。旧配置指纹失配、回放被拒；重算后栈峰值不变，但封闭区间 950→1440us，
   high 最坏响应 1640us 超过 1400us，该组合被标记响应违约并禁止交付。
3. **恢复程序、仅给新外设留内存**：同一固件放到 NANO_P，响应承诺不变；共享栈仍
   放得下，隔离栈因保留区碎片放不下，缺口精确到栈区与空闲块尺寸。NANO_F 进一步
   演示“空闲总量够却纯因碎片失败”。
4. **告警交班簿**：把回放的真实完成历史接成回执、根告警与复核派单，验证两条同种
   告警究竟是重寄还是实质另开（见上节）。

## 描述文件文法（节选）

```
program 名称 {
    mode 名称 entry 入口 ;
    irq high|low handler 函数 arrivals N per_period ;
    func 名称(frame N bytes, work N us) [: mode 名称] {
        call 函数 ;
        irq on|off high|low|all ;
        region 名称 open high, low { ... }
    }
}

board 名称 {
    ram N bytes ;
    reserve 名称 [起, 止) ;
    period N us ;
    deadline high|low N us ;
}
```

中断处理函数不能被前台直接 `call`（只能由硬件进入），也不能限定模式；
保留区重叠或越界、模式专用函数不可达等都会在解析期报错。
