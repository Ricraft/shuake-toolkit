"""Thin pywebview API adapter for :class:`UnifiedLauncher`.

Keeping the bridge free of UI and process-management logic makes the public
surface easy to inspect and test without coupling JavaScript to the large
launcher implementation.
"""


class WebLauncherAPI:
    """Expose the deliberately small API that JavaScript is allowed to call."""

    def __init__(self, launcher):
        self._launcher = launcher

    def get_initial_state(self):
        return self._launcher.get_web_initial_state()

    def get_runtime_state(self):
        return self._launcher.get_web_runtime_state()

    def get_latest_launcher_changelog(self, refresh=False):
        return self._launcher._get_launcher_update_service().get_latest_changelog(refresh=refresh)

    def get_preferences(self):
        return self._launcher.get_web_preferences()

    def save_settings(self, payload):
        return self._launcher.save_settings_from_web(payload)

    def save_preference(self, payload):
        return self._launcher.save_web_preference(payload)

    def perform_action(self, action, script_type=None):
        return self._launcher.perform_web_action(action, script_type)

    def toggle_yatori(self):
        return self._launcher.toggle_web_runtime("yatori")

    def toggle_autovisor(self):
        return self._launcher.toggle_web_runtime("autovisor")

    def detect_browser_path(self, browser_name="Chrome"):
        return self._launcher.detect_browser_path_for_web(browser_name)

    def browse_browser_path(self):
        return self._launcher.browse_browser_path_for_web()

    def test_ai_connectivity(self, config):
        return self._launcher.test_ai_connectivity_from_web(config)

    def fetch_model_list(self, config):
        return self._launcher.fetch_model_list_from_web(config)

    def chat_with_ai(self, payload):
        return self._launcher.chat_with_ai_from_web(payload)

    def get_qb_settings(self):
        return self._launcher.get_qb_settings_from_web()

    def save_qb_settings(self, payload):
        return self._launcher.save_qb_settings_from_web(payload)

    def test_question_bank_provider(self, payload):
        return self._launcher.test_question_bank_provider_from_web(payload)

    def import_qb_provider_config(self, payload):
        return self._launcher.import_qb_provider_config_from_web(payload)

    def get_autovisor_courses(self, account_index=0):
        return self._launcher.get_autovisor_courses_from_web(
            account_index,
            force_refresh=True,
        )

    def get_xuexitong_courses(self, account_index=0):
        return self._launcher.get_xuexitong_courses_from_web(
            account_index,
            force_refresh=True,
        )

    def cancel_shutdown(self):
        return self._launcher._cancel_shutdown()

    def export_logs(self, tab, text):
        return self._launcher.export_logs_to_file(tab, text)

    def start_practice_mode(self, account_index=0):
        return self._launcher.start_practice_mode_from_web(account_index)

    def stop_practice_mode(self):
        return self._launcher.stop_practice_mode_from_web()

    def tianyi_agent_chat(self, payload):
        return self._launcher.tianyi_agent_chat_from_web(payload)

    def confirm_tianyi_action(self, payload):
        return self._launcher.confirm_tianyi_action_from_web(payload)

    def cancel_tianyi_action(self, payload):
        return self._launcher.cancel_tianyi_action_from_web(payload)

    def get_course_plans(self):
        return self._launcher.get_course_plans_from_web()

    def save_course_plans(self, payload):
        return self._launcher.save_course_plans_from_web(payload)

    def resolve_course(self, query, core=None, account_index=0):
        return self._launcher.resolve_course_from_web(
            query,
            core,
            account_index,
        )

    def get_zhs_state(self, account_index=0):
        return self._launcher.get_zhs_state_from_web(account_index)

    def save_zhs_settings(self, payload):
        return self._launcher.save_zhs_settings_from_web(payload)

    def start_zhs_login(self, account_index=0):
        return self._launcher.start_zhs_login_from_web(account_index)

    def cancel_zhs_login(self, account_index=0):
        return self._launcher.cancel_zhs_login_from_web(account_index)

    def refresh_zhs_session(self, account_index=0):
        return self._launcher.refresh_zhs_session_from_web(account_index)

    def clear_zhs_login(self, account_index=0):
        return self._launcher.clear_zhs_login_from_web(account_index)

    def get_zhs_login_state(self, account_index=0):
        return self._launcher.get_zhs_login_state_from_web(account_index)

    def fetch_zhs_courses(self, account_index=0):
        return self._launcher.fetch_zhs_courses_from_web(account_index)

    def start_zhs(self, payload=None):
        return self._launcher.start_zhs_from_web(payload)

    def stop_zhs(self):
        return self._launcher.stop_zhs_from_web()

    def open_zhs_course_page(self, url=''):
        return self._launcher.open_zhs_course_page_from_web(url)

    def show_zhs_update_dialog(self):
        return self._launcher.show_zhs_update_dialog()

    def install_zhs_update(self, payload=None):
        release_info = None
        if isinstance(payload, dict):
            release_info = payload.get('releaseInfo')
        return self._launcher.install_zhs_update_async(release_info)

    def start_course(self, payload):
        return self._launcher.start_course_from_web(payload)
