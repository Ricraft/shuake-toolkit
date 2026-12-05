(() => {
    const byId = id => document.getElementById(id);
    const overlay = byId('onboarding-overlay');
    if (!overlay) return;

    const titles = ['核心、账号与课程', 'AI 与第三方题库', '自动化设置', '确认配置'];
    const cores = {yatori: 'Yatori 通用平台', autovisor: 'Autovisor 旧智慧树', zhs: 'ZHS 新智慧树'};
    const descriptions = {
        yatori: '支持学习通等平台',
        autovisor: '账号密码或扫码登录',
        zhs: '使用智慧树 App 扫码登录',
    };
    const automation = {
        autoStart: ['开机自动启动', '会写入 Windows 启动项，可在系统启动应用中撤销。'],
        autoShutdown: ['任务完成后自动关机', '关机倒计时开始后可在启动器中取消。'],
        closeLauncherOnComplete: ['完成后关闭启动器', ''],
        minimizeToTray: ['最小化到托盘', ''],
        startMinimized: ['启动时最小化', ''],
    };
    const qbFields = {
        ai_enabled: ['启用题库 AI', 'checkbox'],
        ai_type: ['AI 提供商', 'provider'],
        ai_url: ['AI 接口地址', 'url'],
        ai_model: ['模型名称', 'text'],
        ai_api_key: ['AI API Key', 'password'],
        third_party_enabled: ['启用第三方题库', 'checkbox'],
        third_party_order: ['查询优先级', 'order'],
        third_party_timeout: ['单次超时（秒）', 'number'],
        yanxi_enabled: ['启用言希', 'checkbox'],
        yanxi_token: ['言希 Token', 'password'],
        yanxi_url: ['言希查询地址', 'url'],
        yanxi_info_url: ['言希额度地址', 'url'],
        zerror_official_enabled: ['启用 Zerror 官方', 'checkbox'],
        zerror_official_token: ['Zerror 官方 Token', 'password'],
        zerror_official_url: ['Zerror 官方查询地址', 'url'],
    };

    const versionOf = version => String(version || '').replace(/^v/i, '');
    const currentVersion = () => versionOf(state.runtime?.launcher_version);
    const savedState = () => ({
        completedVersion: '', dismissedVersion: '', skippedSteps: [], step: 0, core: '',
        ...state.preferences.onboardingState,
    });
    const isInstalled = key => Boolean(state.runtime?.installed?.[key]);
    const input = name => byId('ob-' + name);
    const value = name => input(name)?.value || '';
    const isChecked = name => Boolean(input(name)?.checked);
    const account = key => key === 'yatori'
        ? settings?.yatori?.users?.[0] || {}
        : settings?.autovisor?.accounts?.[0] || {};
    let settings, qb, progress, core, step, mode, previousFocus;
    let busy = false;
    let dirty = false;
    let touchedQb = false;
    let selectedCourses = new Set();
    let coursesEdited = false;
    let zhsSession = null;
    let qrTimer = null;
    let qrGeneration = 0;
    let initialCheckDone = false;
    let background = [];

    function setError(message = '') {
        const box = input('error');
        box.textContent = message;
        box.hidden = !message;
    }

    function updateResume() {
        const mark = savedState();
        byId('onboarding-resume-card').hidden = !(mark.step || mark.skippedSteps.length);
    }

    async function persistProgress(change) {
        const next = {...progress, core, ...change};
        if (mode !== 'upgrade') next.startedVersion = currentVersion();
        await required(await savePreferencesInBackground({onboardingState: next}), '无法保存引导进度');
        progress = next;
        state.preferences.onboardingState = next;
        persistStoredPreferences();
        updateResume();
    }

    function required(result, fallback) {
        if (!result?.ok) throw new Error(result?.message || fallback);
        return result;
    }

    async function run(action) {
        if (busy) return;
        const buttons = Array.from(overlay.querySelectorAll('button:not([disabled])'));
        const next = input('next');
        const label = next.textContent;
        busy = true;
        overlay.setAttribute('aria-busy', 'true');
        buttons.forEach(button => { button.disabled = true; });
        if (!next.hidden) next.textContent = '处理中…';
        setError();
        try {
            await action();
        } catch (error) {
            setError(error?.message || '操作未完成，请重试');
        } finally {
            busy = false;
            overlay.removeAttribute('aria-busy');
            buttons.forEach(button => { button.disabled = false; });
            if (next.textContent === '处理中…') next.textContent = label;
            input('back').disabled = step <= 1;
        }
    }

    function label(id, caption, kind = 'text') {
        return '<label>' + caption + '<input id="ob-' + id + '" class="input-field" type="' +
            kind + '"' + (kind === 'password' ? ' autocomplete="off"' : '') + '></label>';
    }

    function select(id, caption, options) {
        return '<label>' + caption + '<select id="ob-' + id + '" class="input-field">' +
            options + '</select></label>';
    }

    function button(id, text, action) {
        const element = document.createElement('button');
        element.id = 'ob-' + id;
        element.type = 'button';
        element.className = 'btn btn-outline';
        element.textContent = text;
        element.addEventListener('click', action);
        return element;
    }

    function coreStatus(key) {
        const environment = state.runtime?.core_environment?.[key];
        const version = state.runtime?.versions?.[key] || (key === 'zhs' && state.runtime?.zhs_state?.environment?.version);
        return [isInstalled(key) ? '已安装' : '未安装', version || '', environment?.message || ''].filter(Boolean).join(' · ');
    }

    function renderCores() {
        input('cores').innerHTML = Object.entries(cores).map(([key, name]) =>
            '<label><input name="ob-core" type="radio" value="' + key + '"' +
            (key === core ? ' checked' : '') + '> <strong>' + name + '</strong><small>' +
            escapeHtml(coreStatus(key)) + '</small><small>' + descriptions[key] + '</small></label>'
        ).join('');
        renderAccount();
    }

    function renderAccount() {
        stopQr();
        const panel = input('account');
        panel.replaceChildren();
        coursesEdited = false;
        input('course-list').hidden = true;
        input('course-list').replaceChildren();
        selectedCourses = new Set();
        if (!core) return;
        const existing = account(core);
        if (core === 'yatori') {
            selectedCourses = new Set(existing.coursesCustom?.includeCourses || []);
            panel.innerHTML = '<div class="onboarding-grid">' +
                select('platform', '账号类型', renderYatoriPlatformOptions(existing.accountType)) +
                label('remark', '备注名称') + label('account-name', '登录账号') +
                label('password', '密码 / Cookie / Token', 'password') +
                '<label class="onboarding-span-2">站点地址<input id="ob-site" class="input-field" type="url"></label>' +
                '<p id="ob-site-hint" class="onboarding-hint onboarding-span-2"></p>' +
                '<label class="onboarding-span-2">只选这些课程（每行一门）<textarea id="ob-course-names" class="input-field" rows="3"></textarea></label>' +
                '</div>';
            input('remark').value = existing.remarkName || '';
            input('account-name').value = existing.account || '';
            input('site').value = existing.url || '';
            input('course-names').value = [...selectedCourses].join('\n');
            input('course-names').addEventListener('input', () => {
                selectedCourses = new Set(value('course-names').split('\n').map(name => name.trim()).filter(Boolean));
                coursesEdited = true;
                input('course-list').hidden = true;
            });
            if (existing.password) input('password').placeholder = '留空沿用已保存凭据';
            const syncPlatform = () => {
                const platform = value('platform');
                input('site-hint').textContent = getYatoriPlatformModeRule(platform).urlHint;
                input('fetch-courses').hidden = platform !== 'XUEXITONG';
            };
            panel.append(button('fetch-courses', '保存账号并获取学习通课程', () => run(fetchCourses)));
            input('platform').addEventListener('change', () => {
                input('course-list').hidden = true;
                input('course-list').replaceChildren();
                coursesEdited = false;
                syncPlatform();
            });
            syncPlatform();
        } else if (core === 'autovisor') {
            selectedCourses = new Set(existing.course_urls || []);
            panel.innerHTML = '<div class="onboarding-grid">' +
                select('login-mode', '登录方式', '<option value="password">账号密码</option><option value="qr">扫码登录</option>') +
                label('account-name', '账号 / 学号') + label('password', '密码', 'password') +
                '<label class="onboarding-span-2">课程链接（每行一条）<textarea id="ob-course-urls" class="input-field" rows="3"></textarea></label></div>';
            input('login-mode').value = existing.login_mode || 'password';
            input('account-name').value = existing.username || '';
            input('course-urls').value = [...selectedCourses].join('\n');
            if (existing.password) input('password').placeholder = '留空沿用已保存密码';
            const syncMode = () => {
                for (const id of ['account-name', 'password']) input(id).closest('label').hidden = value('login-mode') === 'qr';
            };
            input('login-mode').addEventListener('change', syncMode);
            panel.append(button('fetch-courses', '保存账号并获取课程', () => run(fetchCourses)));
            syncMode();
        } else {
            selectedCourses = new Set(state.preferences.zhsSelectedCourses || []);
            panel.innerHTML = '<div class="onboarding-qr"><p id="ob-qr-status" role="status">使用智慧树 App 扫码。</p>' +
                '<img id="ob-qr-image" alt="智慧树登录二维码" hidden></div>';
            panel.append(button('qr-login', '获取二维码', () => run(startQr)));
            panel.append(button('fetch-courses', '获取课程', () => run(fetchCourses)));
            const generation = qrGeneration;
            void apiCall('get_zhs_login_state', 0).then(result => {
                if (generation === qrGeneration && result?.ok) updateQr(result);
            }).catch(() => {});
        }
    }

    async function saveAccount() {
        if (!core) throw new Error('请选择一个核心，或暂时跳过。');
        if (!isInstalled(core)) throw new Error(cores[core] + ' 尚未安装，可先跳过此步。');
        if (core === 'zhs') {
            if (!zhsSession?.logged_in) throw new Error('请先扫描二维码登录 ZHS，或暂时跳过。');
            if (coursesEdited) await saveOption('zhsSelectedCourses', [...selectedCourses]);
            return;
        }

        const existing = account(core);
        let payload;
        if (core === 'yatori') {
            const user = {
                ...existing, accountType: value('platform'), remarkName: value('remark').trim() || '账号 1',
                url: value('site').trim(), account: value('account-name').trim(),
                password: value('password') || existing.password || '',
                coursesCustom: {...existing.coursesCustom},
            };
            if (!user.account || !user.password) throw new Error('请填写 Yatori 账号和密码，或暂时跳过。');
            if (getYatoriPlatformModeRule(user.accountType).requireUrl && !user.url) throw new Error('请填写该平台的站点地址。');
            if (coursesEdited) user.coursesCustom.includeCourses = [...selectedCourses];
            payload = {yatori: {users: [user, ...(settings.yatori?.users || []).slice(1)]}};
        } else {
            const mode = value('login-mode');
            const next = {
                ...normalizeAutovisorAccount(existing), login_mode: mode, username: mode === 'qr' ? (existing.username || '') : value('account-name').trim(),
                password: mode === 'qr' ? (existing.password || '') : value('password') || existing.password || '',
                enable_hide_window: mode !== 'qr' && !!existing.enable_hide_window,
                course_urls: value('course-urls').split('\n').map(url => url.trim()).filter(Boolean),
            };
            if (mode === 'password' && (!next.username || !next.password)) throw new Error('请填写 Autovisor 账号和密码，或选择扫码登录。');
            payload = {autovisor: {...settings.autovisor, accounts: [next, ...(settings.autovisor?.accounts || []).slice(1)]}};
            selectedCourses = new Set(next.course_urls);
        }
        await settingsSaveTail;
        const result = required(await apiCall('save_settings', payload), '保存账号失败');
        settings = normalizeSettings(result.state?.settings || {...settings, ...payload});
        dirty = false;
    }

    function updateQr(result) {
        const login = result.login || result.snapshot || result;
        zhsSession = result.session || zhsSession;
        const status = input('qr-status');
        const image = input('qr-image');
        if (!status || !image) return;
        if (login.status === 'success') zhsSession = {logged_in: true};
        status.textContent = zhsSession?.logged_in ? '已登录，可以获取课程。' : login.message || '使用智慧树 App 扫码。';
        image.hidden = !login.image || Boolean(zhsSession?.logged_in);
        if (!image.hidden) image.src = login.image;
        else image.removeAttribute('src');
    }

    function stopQr() {
        qrGeneration++;
        clearTimeout(qrTimer);
        qrTimer = null;
    }

    async function startQr() {
        stopQr();
        zhsSession = null;
        const generation = qrGeneration;
        const result = required(await apiCall('start_zhs_login', 0), '无法开始扫码登录');
        updateQr(result);
        const expires = Date.now() + 180000;
        const poll = async () => {
            if (generation !== qrGeneration) return;
            try {
                const response = required(await apiCall('get_zhs_login_state', 0), '无法读取扫码状态');
                if (generation !== qrGeneration) return;
                updateQr(response);
                if (zhsSession?.logged_in) {
                    void run(fetchCourses);
                    return;
                }
                if (['expired', 'error', 'cancelled'].includes(response.login?.status) || Date.now() >= expires) {
                    input('qr-image').hidden = true;
                    setError('扫码未完成或二维码已过期，请重新获取。');
                    return;
                }
                qrTimer = setTimeout(poll, 1500);
            } catch (error) {
                if (generation === qrGeneration) setError(error.message);
            }
        };
        qrTimer = setTimeout(poll, 1500);
    }

    async function fetchCourses() {
        await saveAccount();
        let result;
        if (core === 'yatori') result = await apiCall('get_xuexitong_courses', 0);
        else if (core === 'autovisor') result = await apiCall('get_autovisor_courses', 0);
        else result = await apiCall('fetch_zhs_courses', 0);
        if (!result?.ok) throw new Error((result?.message || '课程拉取失败') + '。可重试或稍后选择。');
        const panel = input('course-list');
        panel.hidden = false;
        panel.replaceChildren();
        const fetchedCourses = (result.courses || []).map(course => ({
            name: course.label || course.name || course.title || '',
            key: core === 'zhs' ? course.key : core === 'yatori' ? course.name : course.url || course.link,
        })).filter(course => course.key);
        if (!fetchedCourses.length) panel.textContent = '暂无课程，可以稍后再选。';
        for (const course of fetchedCourses) {
            const row = document.createElement('label');
            const check = document.createElement('input');
            check.type = 'checkbox';
            check.checked = selectedCourses.has(course.key);
            check.addEventListener('change', () => {
                coursesEdited = dirty = true;
                if (check.checked) selectedCourses.add(course.key);
                else selectedCourses.delete(course.key);
                if (core === 'autovisor') input('course-urls').value = [...selectedCourses].join('\n');
                if (core === 'yatori') input('course-names').value = [...selectedCourses].join('\n');
            });
            row.append(check, document.createTextNode(course.name || course.key));
            panel.append(row);
        }
    }

    function renderQb() {
        const makeField = name => {
            const [caption, kind] = qbFields[name];
            if (kind === 'checkbox') return '<label class="onboarding-switch"><input id="ob-' + name + '" type="checkbox"> ' + caption + '</label>';
            if (kind === 'provider') {
                const options = [...byId('qb-ai-type').options].map(option =>
                    '<option value="' + escapeHtml(option.value) + '">' + escapeHtml(option.textContent) + '</option>').join('');
                return select(name, caption, options);
            }
            if (kind === 'order') return select(name, caption, '<option value="yanxi">言希优先</option><option value="zerror_official">Zerror 官方优先</option>');
            return label(name, caption, kind);
        };
        input('qb').innerHTML =
            '<section class="onboarding-section">' +
                '<div class="onboarding-section-head"><div><h3>题库 AI</h3>' +
                '<p class="onboarding-hint">用于题库服务兜底，并同步给 Yatori 和 ZHS。</p></div>' +
                makeField('ai_enabled') + '</div>' +
                '<div class="onboarding-grid">' +
                    makeField('ai_type') + makeField('ai_model') +
                    '<div class="onboarding-span-2">' + makeField('ai_url') + '</div>' +
                    '<div class="onboarding-span-2">' + makeField('ai_api_key') + '</div>' +
                '</div>' +
            '</section>' +
            '<section class="onboarding-section">' +
                '<div class="onboarding-section-head"><div><h3>第三方题库</h3>' +
                '<p class="onboarding-hint">本地题库和缓存未命中时，按优先级查询已启用的题库。</p></div>' +
                makeField('third_party_enabled') + '</div>' +
                '<div id="ob-providers">' +
                    '<div class="onboarding-grid">' + makeField('third_party_order') + makeField('third_party_timeout') + '</div>' +
                    '<div class="onboarding-provider"><div class="onboarding-provider-head"><h4>言希</h4>' +
                        makeField('yanxi_enabled') + '</div>' +
                        '<div class="onboarding-grid">' +
                            '<div class="onboarding-span-2">' + makeField('yanxi_token') + '</div>' +
                            makeField('yanxi_url') + makeField('yanxi_info_url') +
                        '</div></div>' +
                    '<div class="onboarding-provider"><div class="onboarding-provider-head"><h4>Zerror 官方</h4>' +
                        makeField('zerror_official_enabled') + '</div>' +
                        '<div class="onboarding-grid">' +
                            '<div class="onboarding-span-2">' + makeField('zerror_official_token') + '</div>' +
                            '<div class="onboarding-span-2">' + makeField('zerror_official_url') + '</div>' +
                        '</div></div>' +
                    '<p class="onboarding-hint">ZHS 只同步言希；Zerror 官方用于连接本地题库的核心。</p>' +
                    '<div class="onboarding-upgrade-actions" id="ob-tests"></div>' +
                '</div>' +
            '</section>';
        for (const [key, [, kind]] of Object.entries(qbFields)) {
            if (kind === 'checkbox') input(key).checked = Boolean(qb[key]);
            else input(key).value = kind === 'order' ? qb[key]?.[0] || 'yanxi' : qb[key] ?? '';
        }
        const toggle = () => { input('providers').hidden = !isChecked('third_party_enabled'); };
        input('third_party_enabled').addEventListener('change', toggle);
        toggle();
        input('tests').append(
            button('test-yanxi', '测试言希并查看额度', () => run(() => testProvider('yanxi'))),
            button('test-zerror', '测试 Zerror（消耗 1 次调用）', () => run(() => testProvider('zerror_official')))
        );
        const output = document.createElement('p');
        output.id = 'ob-qb-test-result';
        output.setAttribute('role', 'status');
        input('tests').append(output);
    }

    async function saveQb(force = false) {
        if (!touchedQb && !force) return;
        const payload = {...gatherQbSettings(), ...qb};
        for (const [key, [, kind]] of Object.entries(qbFields)) {
            if (kind === 'checkbox') payload[key] = isChecked(key);
            else if (kind === 'number') payload[key] = Number(value(key));
            else if (kind !== 'order') payload[key] = value(key).trim();
        }
        const providers = ['yanxi', 'zerror_official'];
        for (const provider of providers) {
            if (payload[provider + '_enabled'] && !payload[provider + '_token']) throw new Error('请为已启用的第三方题库填写 Token。');
        }
        const preferred = value('third_party_order');
        const enabled = providers.filter(provider => payload[provider + '_enabled']);
        const first = enabled.length && !enabled.includes(preferred) ? enabled[0] : preferred;
        payload.third_party_order = [first, ...providers.filter(provider => provider !== first)];
        await Promise.all([settingsSaveTail, qbSettingsSaveTail]);
        const result = required(await apiCall('save_qb_settings', payload), '保存题库设置失败');
        qb = {...payload, ...result.provider_token_masks};
        loadQbSettings(qb);
        if (result.yatori_ai_synced) void refreshSyncedYatoriAi(latestQbSettingsSaveSequence);
        for (const [key, token] of Object.entries(result.provider_token_masks || {})) {
            if (input(key)) input(key).value = token;
        }
        input('third_party_order').value = first;
        touchedQb = dirty = false;
    }

    async function testProvider(provider) {
        input('qb-test-result').textContent = '';
        if (!value(provider + '_token').trim()) throw new Error('请先填写对应题库的 Token。');
        await saveQb(true);
        const result = required(await apiCall('test_question_bank_provider', {provider}), '题库连接失败');
        input('qb-test-result').textContent = Number.isInteger(result.times)
            ? (result.message || '连接成功') + '，剩余 ' + result.times + ' 次'
            : result.message || '连接成功';
    }

    function renderAutomation() {
        input('automation').innerHTML = '<div class="onboarding-grid onboarding-grid-3">' + Object.entries(automation).map(([key, [name, hint]]) =>
            '<div class="onboarding-block"><label><input type="checkbox" id="ob-' + key + '"' +
            (state.preferences[key] ? ' checked' : '') + '> <span>' + name + '</span></label>' +
            (hint ? '<p class="onboarding-hint">' + hint + '</p>' : '') + '</div>'
        ).join('') + '</div>';
    }

    async function saveOption(key, next) {
        const previous = state.preferences[key];
        try {
            required(await savePreference(key, next), '保存设置失败');
        } catch (error) {
            state.preferences[key] = previous;
            persistStoredPreferences();
            throw error;
        }
        syncPreferenceControls();
    }

    async function saveAutomation() {
        for (const key of Object.keys(automation)) {
            const checked = isChecked(key);
            if (checked === Boolean(state.preferences[key])) continue;
            if (key === 'autoShutdown' && checked && !window.confirm('开启后，任务完成时会自动关机。你可以在倒计时期间取消。确定开启？')) {
                input(key).checked = false;
                throw new Error('已取消开启自动关机。');
            }
            await saveOption(key, checked);
        }
        dirty = false;
    }

    function renderSummary() {
        const existing = account(core);
        const accountName = core === 'yatori' ? existing.account : existing.username;
        const masked = accountName ? accountName.slice(0, 1) + '•••' : '未填写';
        const skipped = progress.skippedSteps.map(number => titles[number - 1]);
        const lines = [
            '核心：' + (core ? cores[core] + ' · ' + coreStatus(core) : '核心未选择'),
            '账号：' + (!core ? '未设置' : core === 'zhs' ? (zhsSession?.logged_in ? '已扫码登录' : '未确认登录') :
                core === 'autovisor' && existing.login_mode === 'qr' ? '扫码登录' : masked),
            '已选课程：' + selectedCourses.size + ' 门',
            '题库 AI：' + (qb.ai_enabled ? '已启用 · ' + qb.ai_type : '未启用'),
            '第三方题库：' + (qb.third_party_enabled ? [
                qb.yanxi_enabled && '言希', qb.zerror_official_enabled && 'Zerror 官方',
            ].filter(Boolean).join('、') || '无已启用题库' : '未启用'),
            '开机自启：' + (state.preferences.autoStart ? '开启' : '关闭') + ' · 自动关机：' + (state.preferences.autoShutdown ? '开启' : '关闭'),
            '跳过项：' + (skipped.join('、') || '无'),
        ];
        input('summary').innerHTML = '<ul>' + lines.map(line => '<li>' + escapeHtml(line) + '</li>').join('') + '</ul>';
    }

    function showStep() {
        const upgrade = mode === 'upgrade';
        byId('onboarding-steps').hidden = upgrade;
        byId('ob-upgrade').hidden = !upgrade;
        byId('onboarding-title').textContent = upgrade ? '新版本亮点与配置检查' : titles[step - 1];
        for (const section of overlay.querySelectorAll('[data-onboarding-step]')) {
            section.hidden = upgrade || Number(section.dataset.onboardingStep) !== step;
        }
        byId('onboarding-steps').querySelectorAll('li').forEach((item, index) => {
            if (index === step - 1) item.setAttribute('aria-current', 'step');
            else item.removeAttribute('aria-current');
        });
        input('back').hidden = upgrade || step === 1;
        input('next').hidden = upgrade;
        input('next').textContent = step === 4 ? "Let's goooooo!" : '下一步';
        input('skip').textContent = upgrade ? '稍后再说' : '暂时跳过';
        if (!upgrade && step === 4) renderSummary();
        overlay.querySelector('.onboarding-content').scrollTop = 0;
        byId('onboarding-title').focus();
    }

    async function refreshSettings() {
        try {
            const response = await apiCall('get_initial_state');
            if (response?.settings) renderSettings(response.settings);
            if (response?.runtime) applyRuntimeState(response.runtime);
        } catch { /* The files were saved before the display refresh. */ }
    }

    function hide() {
        stopQr();
        overlay.hidden = true;
        document.body.classList.remove('onboarding-open');
        background.forEach(element => { element.inert = false; });
        background = [];
        for (const selector of ['#ob-account', '#ob-qb', '#ob-course-list', '#ob-summary']) {
            document.querySelector(selector).replaceChildren();
        }
        settings = qb = null;
        selectedCourses.clear();
        dirty = touchedQb = false;
        const fallback = [...document.querySelectorAll('.view-page.active button:not([disabled])')]
            .find(element => element.getClientRects().length);
        if (previousFocus?.isConnected && previousFocus !== document.body && previousFocus.getClientRects().length) previousFocus.focus();
        else fallback?.focus();
    }

    function canLeave() {
        return !dirty || window.confirm('离开将丢失尚未保存的内容。确定继续？');
    }

    async function close() {
        if (!canLeave()) return;
        if (mode === 'upgrade') await persistProgress({dismissedVersion: currentVersion()});
        else await persistProgress({step});
        hide();
        void refreshSettings();
    }

    async function next() {
        if (step === 4) {
            await persistProgress({completedVersion: currentVersion(), dismissedVersion: currentVersion(), step: 0,
                skippedSteps: progress.skippedSteps.filter(number => number !== 4)});
            hide();
            void refreshSettings();
            return;
        }
        if (step === 1) await saveAccount();
        if (step === 2) await saveQb();
        if (step === 3) await saveAutomation();
        await persistProgress({step: step + 1, skippedSteps: progress.skippedSteps.filter(number => number !== step)});
        step++;
        if (step === 3) renderAutomation();
        showStep();
    }

    async function skip() {
        if (!canLeave()) return;
        const dismiss = {dismissedVersion: currentVersion()};
        if (mode === 'upgrade') {
            await persistProgress(dismiss);
            hide();
            return;
        }
        const nextStep = step === 4 ? 4 : step + 1;
        await persistProgress({...dismiss, step: nextStep, core: step === 1 ? '' : core,
            skippedSteps: [...new Set([...progress.skippedSteps, step])]});
        core = progress.core;
        dirty = touchedQb = false;
        if (step === 4) {
            hide();
            void refreshSettings();
            return;
        }
        if (step === 1) renderCores();
        if (step === 2) renderQb();
        step = nextStep;
        if (step === 3) renderAutomation();
        showStep();
    }

    async function back() {
        if (step <= 1) return;
        await persistProgress({step: step - 1});
        step--;
        showStep();
    }

    function configuredInstall() {
        return Boolean(state.settings?.yatori?.users?.some(user => user.account && user.password) ||
            state.settings?.autovisor?.accounts?.some(item => item.username && item.password || item.login_mode === 'qr') ||
            state.runtime?.zhs_state?.session?.logged_in);
    }

    function open(reason = 'manual') {
        if (!currentVersion() || !state.settings) {
            showToast('请等待启动器配置加载完成', 'warning');
            return;
        }
        if (overlay.hidden) {
            previousFocus = document.activeElement;
            background = [...document.body.children].filter(element => element !== overlay && !element.inert);
            background.forEach(element => { element.inert = true; });
        }
        progress = savedState();
        mode = reason === 'upgrade' ? 'upgrade' : 'full';
        step = reason === 'resume' ? progress.step || progress.skippedSteps[0] || 1 :
            reason === 'first' ? progress.step || 1 : 1;
        core = reason === 'resume' || reason === 'first' ? progress.core : '';
        settings = state.settings;
        qb = gatherQbSettings();
        selectedCourses = new Set();
        zhsSession = state.runtime?.zhs_state?.session || null;
        if (core === 'yatori') selectedCourses = new Set(account(core).coursesCustom?.includeCourses || []);
        if (core === 'autovisor') selectedCourses = new Set(account(core).course_urls || []);
        if (core === 'zhs') selectedCourses = new Set(state.preferences.zhsSelectedCourses || []);
        dirty = touchedQb = false;
        input('upgrade-result').replaceChildren();
        setError();
        if (mode === 'full') {
            renderCores();
            renderQb();
            renderAutomation();
        }
        document.body.classList.add('onboarding-open');
        overlay.hidden = false;
        showStep();
    }

    async function checkConfig() {
        const selected = state.preferences.batchTargets || Object.keys(cores).filter(isInstalled);
        const issues = [];
        if (!selected.length) issues.push('尚未选择启动核心');
        for (const key of selected) {
            if (!cores[key]) continue;
            if (!isInstalled(key)) { issues.push(cores[key] + ' 尚未安装'); continue; }
            const phase = state.runtime?.core_environment?.[key]?.phase;
            if (['missing', 'failed', 'preparing'].includes(phase)) issues.push(cores[key] + ' 的运行环境尚未就绪');
            if (key === 'yatori' && !settings.yatori?.users?.some(user => user.account && user.password)) issues.push('Yatori 缺少完整账号');
            if (key === 'autovisor' && !settings.autovisor?.accounts?.some(item => item.login_mode === 'qr' || item.username && item.password)) issues.push('Autovisor 缺少可用账号');
            if (key === 'zhs') {
                const login = required(await apiCall('get_zhs_login_state', 0), '无法读取 ZHS 登录状态');
                if (!login.session?.logged_in && login.login?.status !== 'success') issues.push('ZHS 尚未确认登录');
            }
        }
        if (qb.ai_enabled && ![qb.ai_url, qb.ai_model, qb.ai_api_key].every(item => String(item || '').trim())) issues.push('题库 AI 缺少地址、模型或 API Key');
        if (qb.third_party_enabled) {
            if (qb.yanxi_enabled && !qb.yanxi_token) issues.push('言希缺少 Token');
            if (qb.zerror_official_enabled && !qb.zerror_official_token) issues.push('Zerror 官方缺少 Token');
        }
        const result = input('upgrade-result');
        result.textContent = issues.length ? issues.join('\n') + '\n可运行完整引导补齐配置。' : '已检查所选核心的本地配置，未发现缺项。';
        if (issues.length) {
            result.append(document.createElement('br'), button('fix', '补齐配置', () => open('manual')));
        }
    }

    byId('onboarding-resume-btn').addEventListener('click', () => open('resume'));
    byId('onboarding-manual-btn').addEventListener('click', () => open('manual'));
    input('close').addEventListener('click', () => run(close));
    input('next').addEventListener('click', () => run(next));
    input('skip').addEventListener('click', () => run(skip));
    input('back').addEventListener('click', () => run(back));
    input('rerun').addEventListener('click', () => open('manual'));
    input('check').addEventListener('click', () => run(checkConfig));
    input('highlights').addEventListener('click', () => run(async () => {
        const result = required(await apiCall('get_latest_launcher_changelog'), '无法读取新版本说明');
        if (versionOf(result.version) !== currentVersion()) throw new Error('暂无当前版本的在线说明。');
        input('upgrade-result').textContent = result.notes || '该版本暂无公开说明。';
    }));
    overlay.addEventListener('input', event => {
        if (event.target.name === 'ob-core') {
            const nextCore = event.target.value;
            if (!nextCore || nextCore === core) return;
            // Switching cores is a deliberate navigation action. Do not block it with
            // a native confirm: the account form is rebuilt for the new core and the
            // previous unsaved draft is intentionally discarded.
            core = nextCore;
            dirty = false;
            coursesEdited = false;
            for (const radio of overlay.querySelectorAll('input[name="ob-core"]')) {
                radio.checked = radio.value === core;
            }
            renderAccount();
        } else if (event.target.closest('[data-onboarding-step]')) {
            dirty = true;
            if (event.target.closest('#ob-qb')) touchedQb = true;
        }
    });
    document.addEventListener('keydown', event => {
        if (overlay.hidden) return;
        if (event.key === 'Escape') {
            event.stopImmediatePropagation();
            event.preventDefault();
            void run(close);
        } else if (event.key === 'Tab') {
            const focusable = [...overlay.querySelectorAll('button, input, select, textarea, a[href]')]
                .filter(item => !item.disabled && item.getClientRects().length);
            const first = focusable[0];
            const last = focusable.at(-1);
            if (!first) return;
            if (event.shiftKey && (document.activeElement === first || !focusable.includes(document.activeElement))) {
                event.preventDefault();
                last.focus();
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault();
                first.focus();
            }
        }
    }, true);

    window.openOnboarding = open;
    window.maybeShowOnboarding = () => {
        updateResume();
        const mark = savedState();
        const version = currentVersion();
        if (!initialized || !version || !state.settings || initialCheckDone) return;
        initialCheckDone = true;
        if (versionOf(mark.completedVersion) === version || versionOf(mark.dismissedVersion) === version) return;
        const previousVersion = versionOf(mark.dismissedVersion || mark.startedVersion);
        if (mark.completedVersion || (previousVersion && previousVersion !== version) ||
            (!mark.step && (mark.existingInstall || !previousVersion && configuredInstall()))) open('upgrade');
        else open('first');
    };
    window.maybeShowOnboarding();
})();
