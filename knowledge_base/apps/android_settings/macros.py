"""Android 系统设置透明快捷宏（自动挂载为 `macros.settings.*` 与 `macros.android_settings.*`）。"""
ALIAS = "settings"


def search_setting(query):
    """在系统设置顶部「搜索设置」框输入官方设置名称并提交（兼容热恢复二级子页与误退桌面自愈）。"""
    if not see(exact_text="搜索设置"):
        ok = macros.back_until("系统设置主页（顶部显示「搜索设置」搜索框）", max_backs=4, on_miss="return_false", exact_text="搜索设置")
        if not ok and not see(exact_text="搜索设置"):
            if any(h in str((foreground_app() or {}).get("package") or "").lower() for h in ("launcher", "miui.home", "trebuchet", "quickstep")):
                macros.open_app("设置", package="com.android.settings")
            if not see(exact_text="搜索设置"):
                escalate("多次返回后仍未看到系统设置顶部「搜索设置」框")
    tap(exact_text="搜索设置", intent="系统设置顶部「搜索设置」搜索框", wait="navigate")
    if see("系统设置搜索输入框内已有旧词或右侧可见清除叉号(×)按钮"):
        try:
            tap(intent="系统设置搜索框右侧清除旧词的叉号(×)按钮", wait="instant")
        except ActionError:
            pass
    type_text(query, wait="instant")
    tap(intent="已在系统设置搜索框输完关键词，点击软键盘右下角的搜索/回车确认按钮提交搜索", wait="load")


def tap_search_result(title, subtitle=None):
    """在系统设置搜索结果页屏蔽顶部搜索输入框回显词，按标题与可选副标题精准点击下方结果卡片。"""
    q, sub = str(title or "").strip(), str(subtitle or "").strip()
    for it in [x for x in extract_items() if x.xy[1] > 145]:
        # extract_items joins multi-block card text with " | " (single line), so split on both "|" and "\n"
        parts = [p.strip() for p in re.split(r"\s*\|\s*|\n", str(it.text or "")) if p.strip()]
        if parts and parts[0] == q and (not sub or sub in str(it.text or "")):
            tap(it, wait="navigate")
            return True
    hint = f"（副标题包含「{sub}」）" if sub else ""
    tap(intent=f"系统设置搜索结果列表中顶部搜索框下方、主标题为「{q}」{hint}的结果卡片（勿点顶部搜索框）", wait="navigate")
    return True
