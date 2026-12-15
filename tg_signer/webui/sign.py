import json
from typing import Dict

from nicegui import ui
from pydantic import TypeAdapter

from tg_signer.webui.account_login import AccountLoginSession, user_info_block
from tg_signer.webui.common import notify_error, state
from tg_signer.webui.data import (
    CONFIG_META,
    ConfigKind,
    delete_config,
    list_task_names,
    load_config,
    save_config,
)
from tg_signer.webui.interactive import InteractiveSignerConfig
from tg_signer.webui.task_history import (
    TASK_ACCOUNTS_FILE,
    TASK_HISTORY_DEBOUNCE_SEC,
    TASK_HISTORY_FILE,
    TASK_HISTORY_LIMIT,
    _persist_task_history,
    _read_task_history,
    _task_accounts_path,
    _task_history_fingerprint,
    _task_history_path,
    _write_task_history,
    append_task_history,
    flush_task_history,
    load_task_accounts,
    load_task_history,
    save_task_binding,
    save_task_history,
    update_task_history,
)
from tg_signer.webui.task_panel import (
    TaskRunnerBlock,
    _combo_sub_accounts,
    build_combo_sub_spec,
)

__all__ = [
    "SIGNER_TEMPLATE",
    "TASK_ACCOUNTS_FILE",
    "TASK_HISTORY_DEBOUNCE_SEC",
    "TASK_HISTORY_FILE",
    "TASK_HISTORY_LIMIT",
    "AccountLoginSession",
    "BaseConfigBlock",
    "SignerBlock",
    "TaskRunnerBlock",
    "_combo_sub_accounts",
    "_persist_task_history",
    "_read_task_history",
    "_task_accounts_path",
    "_task_history_fingerprint",
    "_task_history_path",
    "_write_task_history",
    "append_task_history",
    "build_combo_sub_spec",
    "flush_task_history",
    "load_task_accounts",
    "load_task_history",
    "save_task_binding",
    "save_task_history",
    "update_task_history",
    "user_info_block",
]

SIGNER_TEMPLATE: Dict[str, object] = {
    "chats": [
        {
            "chat_id": "@channel_or_user",
            "message_thread_id": None,
            "name": "示例任务",
            "delete_after": None,
            "actions": [{"action": 1, "text": "签到"}],
            "action_interval": 1,
        }
    ],
    "sign_at": "0 6 * * *",
    "random_seconds": 0,
    "sign_interval": 1,
}


class BaseConfigBlock:
    def __init__(
        self,
        kind: ConfigKind,
        template: Dict[str, object],
    ):
        self.kind = kind
        self.template = template
        self.title = "签到配置 (signer)"
        self.root_dir, self.cfg_cls = CONFIG_META[kind]
        ui.label(self.title).classes("text-lg font-semibold")
        ui.label(f"目录: {self.root_dir}/<name>/config.json").classes(
            "text-sm text-gray-500"
        )
        with ui.row().classes("items-end w-full gap-3"):
            self.select = ui.select(
                label="选择配置",
                options=[],
                with_input=True,
                on_change=self.load_current,
            ).classes("min-w-[240px]")
            ui.button("重置", on_click=self.clear_selection).props("outline")
            self.name_input = ui.input(
                label="保存为/新建名称",
                placeholder="my_task",
            ).classes("min-w-[200px]")
            ui.button("使用示例", on_click=self.fill_template).props("outline")
            self.setup_toolbar()

        schema = TypeAdapter(self.cfg_cls | None).json_schema()

        def on_change(e):
            self.editor.properties["content"] = e.content
            self._sync_preview()

        # 移动端默认只读预览，点「文本编辑」在全屏文本域里改 JSON；
        # 桌面端隐藏预览，继续使用树形编辑器
        self.preview = ui.code("{}", language="json").classes(
            "w-full tgs-config-preview"
        )
        self.editor = ui.json_editor(
            {"content": {"json": None}},
            schema=schema,
            on_change=on_change,
        ).classes("w-full tgs-json-editor")

        with (
            ui.dialog().props(
                "maximized transition-show=fade transition-hide=fade"
            ) as json_dlg,
            ui.card().classes("w-full h-full gap-2 tgs-json-edit-card"),
        ):
            ui.label("编辑 JSON").classes("text-lg font-semibold")
            json_area = (
                ui.textarea()
                .classes("w-full flex-1 font-mono tgs-json-textarea")
                .props("outlined")
            )
            json_err = ui.label("").classes("text-sm text-negative")

            def open_json_editor() -> None:
                current = (self.editor.properties.get("content") or {}).get("json")
                json_area.value = json.dumps(
                    current or {}, ensure_ascii=False, indent=2
                )
                json_err.text = ""
                json_err.update()
                json_dlg.open()

            def apply_json() -> None:
                try:
                    data = json.loads(json_area.value or "{}")
                except Exception as exc:  # noqa: BLE001
                    json_err.text = f"JSON 解析失败：{exc}"
                    json_err.update()
                    return
                self.editor.properties.setdefault("content", {})["json"] = data
                self.editor.update()
                self._sync_preview()
                json_dlg.close()

            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("取消", on_click=json_dlg.close).props("flat")
                ui.button("应用", color="primary", on_click=apply_json)
        self.selected_name: dict[str, str] = {"value": ""}

        # 工具行只有「保存」是主操作，其余用描边/危险描边，避免一排实心按钮
        with ui.row().classes("gap-2 items-center flex-wrap"):
            ui.button("刷新列表", on_click=self.refresh_options).props("outline")
            ui.button("加载", on_click=self.load_current).props("outline")
            ui.button("文本编辑", icon="data_object", on_click=open_json_editor).props(
                "outline"
            ).tooltip("在文本域里直接编辑 JSON，适合手机端")
            ui.button("保存", color="primary", on_click=self.save_current)
            ui.button("删除", on_click=self.delete_current).props(
                "outline color=negative"
            )
        self.setup_footer()

    def clear_selection(self) -> None:
        self.select.value = None
        self.name_input.value = ""
        self.fill_template()
        self.selected_name["value"] = ""

    def _sync_preview(self) -> None:
        """把当前 JSON 同步到移动端只读预览（桌面端该节点被隐藏）。"""
        current = (self.editor.properties.get("content") or {}).get("json")
        try:
            text = json.dumps(current or {}, ensure_ascii=False, indent=2)
        except Exception:  # noqa: BLE001
            text = str(current)
        try:
            self.preview.content = text
            self.preview.update()
        except Exception:  # noqa: BLE001
            pass

    def setup_toolbar(self):
        """Override to add more buttons to the top toolbar"""
        pass

    def setup_footer(self):
        """Override to add more buttons to the bottom footer"""
        pass

    def __call__(self, *args, **kwargs):
        self.refresh_options()

    def refresh_options(self) -> None:
        options = list_task_names(self.kind, state.workdir)
        self.select.options = options
        # 默认选中第一个配置（会触发 load_current 自动加载）
        if options and not self.select.value:
            self.select.value = options[0]
        self.select.update()

    def load_current(self) -> None:
        target = self.select.value
        if not target:
            return
        try:
            entry = load_config(self.kind, target, workdir=state.workdir)
            self.editor.properties["content"]["json"] = entry.payload
            self.name_input.value = entry.name
            self.editor.update()
            self.name_input.update()
            self._sync_preview()
            self.editor.run_editor_method(":expand", "[]", "path => true")
            self.selected_name["value"] = target
            self.on_loaded(target)
        except Exception as exc:  # noqa: BLE001
            notify_error(exc)

    def on_loaded(self, target: str):
        """Hook called after config is loaded"""
        pass

    def save_current(self) -> None:
        target = (self.name_input.value or self.select.value or "").strip()
        if not target:
            ui.notify("请先填写配置名称", type="warning")
            return
        try:
            save_config(
                self.kind,
                target,
                self.editor.properties["content"]["json"] or "{}",
                workdir=state.workdir,
            )
            self.refresh_options()
            self.select.value = target
            self.select.update()
            ui.notify("保存成功", type="positive")
        except Exception as exc:  # noqa: BLE001
            notify_error(exc)

    def fill_template(self) -> None:
        self.editor.properties["content"]["json"] = self.template
        self.editor.update()
        self._sync_preview()

    def delete_current(self) -> None:
        target = (self.select.value or "").strip() or (
            self.name_input.value or ""
        ).strip()
        if not target:
            ui.notify("请选择要删除的配置", type="warning")
            return
        try:
            delete_config(self.kind, target, workdir=state.workdir)
            self.refresh_options()
            if self.select.value == target:
                self.select.value = None
                self.select.update()
            ui.notify("已删除配置", type="positive")
        except Exception as exc:  # noqa: BLE001
            notify_error(exc)


class SignerBlock(BaseConfigBlock):
    def __init__(self, template: Dict[str, object]):
        super().__init__("signer", template)

    def setup_toolbar(self):
        ui.button("交互式配置", on_click=self.open_interactive).props("outline")

    def open_interactive(self):  # tgs-io-allow: 对话框打开时一次性读取
        def on_complete():
            self.refresh_options()
            # If the user saved a config with the same name as currently selected, reload it
            if self.select.value:
                self.load_current()

        initial_config = self.editor.properties["content"].get("json")
        initial_name = self.name_input.value or self.select.value or ""

        wizard = InteractiveSignerConfig(
            state.workdir,
            on_complete=on_complete,
            initial_config=initial_config,
            initial_name=initial_name,
        )
        wizard.open()
