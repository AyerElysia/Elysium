# Spark 上的 QQ 登录方式

2026-11-23 16:26（北京时间），对 Elysium 所用的 `napcat` 实例（WebUI 6099）做只读核查。NapCat 状态返回 QQ 未登录。两版快速登录列表都没有可用账号。已设置自动登录账号，启动时仍需有可用的本机登录凭据。

本机安装包包含快速登录、QQ 号加密码、验证码和新设备验证接口。可在 NapCat WebUI 的 QQ 登录页使用密码流程。是否要求滑块或手机扫码确认新设备取决于 QQ 服务。参考 [NapCat 登录实现](https://github.com/NapNeko/NapCatQQ/blob/main/packages/napcat-framework/napcat.ts)。

核查期间没有提交 QQ 登录或变更配置。
