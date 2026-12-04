# Changelog

## v1.0.0 (2026-12-03)

初版发布。

- 判决体系 FL-01 ~ FL-08：用户域 / 本地域手动字体（Apple 预装白名单）/ 应用私藏仓 / 跨域遮蔽 / 同域重复 / 巨包单字体 / 失主字体目录（--deep）/ 字体缓存（--deep）
- 基线漂移 FL-90/91/92：`--json` 存基线 + `--baseline` 对比新增/消失/增长
- 纯 struct 解析 sfnt/ttc 表目录，seek 定点读 name 表（192MB 巨包不整读）
- 退出码 0/1/2 + `--threshold-exit` 可接 cron
- 不变量自测 28 项（含只读树指纹校验），`--selftest`
- 开发期修复 6 个真 bug：ttc fixture 偏移表头 16B→12B、OTTO 家族名断言、FL-91 断言方向、fixture 填充偏移差 8 字节、512KB 窗口读不到巨包 name 表（重构 seek 定点读）、FL-02 零字体文案矛盾
