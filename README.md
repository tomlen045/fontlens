# fontlens — 字体残留考古镜

> 只读 · 零依赖 · 零联网。扫出 macOS 三个字体域里的「沉淀资产」：用户散装字体、应用私藏字体仓、跨域遮蔽、巨包字体、失主字体目录——删除永远由你决定。

## 它解决什么问题

你以为自己的字体管理是「装了多少管多少」，实际上 macOS 有三个域：

| 域 | 路径 | 谁在写 |
|---|---|---|
| 用户域 | `~/Library/Fonts` | 你手动装的 |
| 本地域 | `/Library/Fonts` | 管理员/安装包塞的 |
| 应用私藏 | `<App>.app/Contents/Resources/fonts` 等 | App 安装时自带，卸载 App 才走 |

真机实测（fontlens 开发机）：用户域 0 个、本地域 1 个系统预装，但**应用私藏仓 2 处共 57.8MB**（wpsoffice 34.3MB + ClassIn 23.5MB）。字体问题从来不在「你装多了」，而在「App 私藏」。

## 判决体系

| 编号 | 级别 | 判决 |
|---|---|---|
| FL-01 | 信息 | 用户域散装字体（`~/Library/Fonts`） |
| FL-02 | 信息 | 本地域手动字体（Apple 预装白名单防误报） |
| FL-03 | 高 | 应用私藏字体仓（>10MB 可调 `--min-mb`） |
| FL-04 | 信息 | 跨域同名家族遮蔽（同名字体多域并存，加载顺序不可控） |
| FL-05 | 信息 | 同域重复版本（同家族多拷贝） |
| FL-06 | 信息 | 巨包单字体（>20MB，多为 CJK 兜底字库） |
| FL-07 | 高 | 失主字体目录（`--deep`：宿主 App 已消失的孤儿字体仓） |
| FL-08 | 信息 | 字体缓存堆积（`--deep`） |
| FL-90 | 基线 | 基线以来新增字体 |
| FL-91 | 基线 | 基线以来消失字体 |
| FL-92 | 基线 | 基线以来体积明显增长 |

## 快速开始

```bash
# 克隆即用（纯 stdlib，无 pip install）
git clone https://gitee.com/tomlen/fontlens.git
cd fontlens

# 常规扫描（用户域/本地域/应用私藏/遮蔽/巨包）
python3 fontlens.py

# 深度模式：加扫失主字体目录 + 字体缓存
python3 fontlens.py --deep

# 私藏仓报告阈值降到 5MB
python3 fontlens.py --min-mb 5

# 基线与漂移（挂 cron 的正确姿势）
python3 fontlens.py --json baseline.json --quiet      # 存基线
python3 fontlens.py --baseline baseline.json          # 之后对比漂移

# 自测（28 项不变量，含只读树指纹校验）
python3 fontlens.py --selftest

# 接 cron：有发现退出码 2，干净退出 0
python3 fontlens.py --threshold-exit; echo $?
```

退出码约定：`0` 干净 / `1` 有发现 / `2` `--threshold-exit` 下有发现（供监控脚本区分「正常有发现」与「异常」）。

## 不变量

1. **只读**：全程不写不删任何字体文件；唯一写入是你显式 `--json` 指定的基线文件。
2. **零联网**：无任何网络调用。
3. **零依赖**：纯 Python 标准库，Python 3.8+ 直接跑。
4. **sfnt 定点解析**：只读字体文件头 + seek 定点读 name 表，192MB 的 Apple Color Emoji.ttc 也不整读进内存；`.ttc` 多 face 逐个枚举。
5. **删除永远由你决定**：fontlens 只出报告，不提供任何删除动作。

## 已知限制（诚实披露）

- **Apple 自带字体的家族名显示 `?`**：系统字体（STHeiti/SFNS/Menlo/Apple Color Emoji 等）使用 Apple 私有 AAT 变体 name 表（格式 0x7c、count=0、非标准 10 字节头），解析出稳定家族名在水很深的启发式里必然产出「版权串当家族名」这类垃圾结果——fontlens 选择诚实显示 `?` 而不是猜。这些字体不参与遮蔽分组（无误报）。你手动安装的常规字体（TTF/OTF 标准 sfnt）全部正确解析。
- FL-07 失主判定基于宿主 App 目录存在性，签名校验不在范围内。
- 应用私藏仓扫描覆盖 `*.app/Contents/Resources` 下的 `fonts`/`font`/`Fonts` 目录与 `~/Library/Application Support` 常见字体仓，非常规位置以 `--deep` 尽力而为。

## 自测

`python3 fontlens.py --selftest`：28 项断言全绿才算发布，覆盖 ttc 多 face 解析、OTTO/CFF 表、白名单豁免、遮蔽分组、孤儿判定、基线漂移方向、**只读树指纹校验**（扫描前后全树哈希必须一致）。

## License

MIT
