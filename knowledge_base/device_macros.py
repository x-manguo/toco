"""设备级全局透明宏（Pixel 8a / 类原生 Android 桌面适配，自动挂载到 `macros.*`）。"""


def open_app(app_name, max_swipes=4, package=None):
    """回桌面拉出应用抽屉，翻找完整露出的目标 App 图标并点击启动（若传 `package` 且已在前台则 0ms 直通；已在桌面 Launcher 则跳过多余 HOME 键）。"""
    fg_pkg = str((foreground_app() or {}).get("package") or "").strip()
    if package and fg_pkg == str(package).strip():
        return True
    fg_low = fg_pkg.lower()
    on_launcher = bool(fg_low and any(h in fg_low for h in ("launcher", "miui.home", "trebuchet", "quickstep")))
    if not on_launcher:
        press_key("HOME", wait="instant")
    icon_cond = f"应用抽屉中「{app_name}」应用图标及名称完整露出且未被底部导航栏遮挡"
    swipe("up", speed="fast", wait="navigate")
    found = False
    for i in range(max_swipes + 1):
        if see(icon_cond):
            found = True
            break
        if i < max_swipes and not swipe("up", wait="instant").changed:
            break
    if not found:
        escalate(f"翻遍应用抽屉仍未找到完整露出的「{app_name}」应用图标")
    tap(
        exact_text=app_name,
        intent=f"优先点击应用抽屉顶部建议行或列表中完整露出的「{app_name}」应用图标",
        wait="launch",
    )
    return True


def back_until(target_page_desc, max_backs=4, on_miss="escalate", exact_text=None):
    """连续按手机物理 BACK 键（非滚回页面顶部），确认回到目标页；若检测到已退回系统桌面（0ms 前台包名）立即停手。"""
    def _at_target():
        if exact_text and see(exact_text=exact_text):
            return True
        return see(f"当前已回到目标页面：{target_page_desc}")

    hit_launcher = False
    for i in range(max_backs):
        if _at_target():
            return True
        fg_pkg = str((foreground_app() or {}).get("package") or "").lower()
        if fg_pkg and any(h in fg_pkg for h in ("launcher", "miui.home", "trebuchet", "quickstep")):
            hit_launcher = True
            break
        if i > 0 and not fg_pkg and see("当前已退出原 App 回到手机系统桌面主页（显示桌面图标壁纸）或应用抽屉"):
            hit_launcher = True
            break
        press_key("BACK", wait="navigate")
    if not hit_launcher and _at_target():
        return True
    if on_miss == "return_false":
        return False
    escalate(f"连续按返回键 {max_backs} 次仍未回到「{target_page_desc}」")
