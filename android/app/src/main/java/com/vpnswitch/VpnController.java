package com.vpnswitch;

import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.SystemClock;
import android.provider.Settings;
import android.util.Log;

import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Вся логика переключения VPN.
 *
 * Чужой VpnService нельзя запустить напрямую, поэтому используются штатные
 * точки управления: broadcast IPNReceiver у Tailscale и activity-alias
 * ProxyShortcutActivity у FreeTurn. У FreeTurn нет toggle: START и STOP —
 * разные явные intent'ы, а START обязан поднять activity, чтобы показать
 * системный диалог согласия на VPN.
 */
public final class VpnController {

    private static final String TAG = "VpnSwitcher";

    private static final String ACTION_TS_CONNECT = "com.tailscale.ipn.CONNECT_VPN";
    private static final String ACTION_TS_DISCONNECT = "com.tailscale.ipn.DISCONNECT_VPN";

    static final String ACTION_FT_START = "com.freeturn.app.START_PROXY";
    private static final String ACTION_FT_STOP = "com.freeturn.app.STOP_PROXY";
    private static final String FT_ENTRY_CLASS =
            "com.freeturn.app.service.ProxyShortcutActivity";

    private static final long POLL_INTERVAL_MS = 350L;

    private static final ExecutorService EXECUTOR = Executors.newSingleThreadExecutor();
    private static final AtomicBoolean APPLYING = new AtomicBoolean(false);

    private interface Condition {
        boolean isTrue();
    }

    private VpnController() {
    }

    /** Запускает применение правила в фоне. Параллельные запуски игнорируются. */
    public static void applyAsync(final Context context, final String reason,
                                  final boolean manual) {
        if (context == null) {
            return;
        }
        if (!APPLYING.compareAndSet(false, true)) {
            Log.i(TAG, "apply пропущен (уже выполняется): " + reason);
            return;
        }
        final Context app = context.getApplicationContext();
        try {
            EXECUTOR.execute(new Runnable() {
                @Override
                public void run() {
                    try {
                        apply(app, reason, manual);
                    } catch (Throwable t) {
                        Log.e(TAG, "apply crashed", t);
                        fail(app, "Ошибка переключения: " + t.getClass().getSimpleName(), null);
                    } finally {
                        APPLYING.set(false);
                        Notifications.updateMonitor(app);
                    }
                }
            });
        } catch (Throwable t) {
            APPLYING.set(false);
            Log.e(TAG, "applyAsync: не удалось поставить задачу", t);
        }
    }

    public static boolean isApplying() {
        return APPLYING.get();
    }

    /**
     * Досрочно отключает Tailscale, если он активен. Выполняется в общей
     * очереди с apply: если применение уже идёт, не вмешиваемся — следующий
     * apply сам решит судьбу Tailscale по текущей сети. Иначе broadcast
     * отключения мог бы отменить параллельное подключение.
     */
    public static void disconnectTailscale(Context context) {
        if (context == null) {
            return;
        }
        final Context app = context.getApplicationContext();
        if (!APPLYING.compareAndSet(false, true)) {
            Log.i(TAG, "disconnectTailscale: apply уже выполняется, пропуск");
            return;
        }
        try {
            EXECUTOR.execute(new Runnable() {
                @Override
                public void run() {
                    try {
                        disconnectTailscaleNow(app);
                    } catch (Throwable t) {
                        Log.e(TAG, "disconnectTailscale crashed", t);
                    } finally {
                        APPLYING.set(false);
                    }
                }
            });
        } catch (Throwable t) {
            APPLYING.set(false);
            Log.e(TAG, "disconnectTailscale: не удалось поставить задачу", t);
        }
    }

    /** Само отключение: только в фоновом потоке, под флагом APPLYING. */
    private static void disconnectTailscaleNow(Context app) {
        VpnState state = NetworkUtils.detectVpn(app);
        if (!state.active || state.type != VpnType.TAILSCALE) {
            Log.i(TAG, "disconnectTailscale: Tailscale не активен, команда не отправлена");
            return;
        }
        send(app, ACTION_TS_DISCONNECT, NetworkUtils.PKG_TAILSCALE);
        Log.i(TAG, "disconnectTailscale: Tailscale отключён досрочно");
    }

    /** Ручное включение/выключение Tailscale в общей очереди с applyAsync. */
    public static boolean manualTailscale(Context context, boolean connect) {
        return manualVpn(context, VpnType.TAILSCALE, connect);
    }

    /** Ручное включение/выключение FreeTurn в общей очереди с applyAsync. */
    public static boolean manualFreeturn(Context context, boolean connect) {
        return manualVpn(context, VpnType.FREETURN, connect);
    }

    /**
     * Общая очередь ручных действий: тот же EXECUTOR и флаг APPLYING, что у
     * applyAsync. false — контроллер занят, команда не отправлена.
     */
    private static boolean manualVpn(final Context context, final VpnType type,
                                     final boolean connect) {
        if (context == null) {
            return false;
        }
        if (!APPLYING.compareAndSet(false, true)) {
            Log.i(TAG, "manualVpn пропущен (уже выполняется): type=" + type
                    + ", connect=" + connect);
            return false;
        }
        final Context app = context.getApplicationContext();
        try {
            EXECUTOR.execute(new Runnable() {
                @Override
                public void run() {
                    try {
                        runManual(app, type, connect);
                    } catch (Throwable t) {
                        Log.e(TAG, "manualVpn crashed: type=" + type, t);
                    } finally {
                        APPLYING.set(false);
                        Notifications.updateMonitor(app);
                    }
                }
            });
            return true;
        } catch (Throwable t) {
            APPLYING.set(false);
            Log.e(TAG, "manualVpn: не удалось поставить задачу", t);
            return false;
        }
    }

    private static void runManual(Context app, final VpnType type, boolean connect) {
        VpnState state = NetworkUtils.detectVpn(app);
        Log.i(TAG, "manualVpn: type=" + type + ", connect=" + connect
                + ", state=" + state.type);
        if (connect) {
            if (state.active) {
                Log.i(TAG, "manualVpn: VPN уже активен, команда не отправлена");
                return;
            }
            if (!start(app, type)) {
                // start() уже записал причину: нет пакета, выключено внешнее
                // управление или показано уведомление для фонового запуска.
                return;
            }
            waitUntil(new Condition() {
                @Override
                public boolean isTrue() {
                    VpnState current = NetworkUtils.detectVpn(app);
                    return current.active && current.type == type;
                }
            }, 15000L);
            if (type == VpnType.TAILSCALE) {
                // Подключение могло снять pending exit node или включить правило.
                ExitNodeController.tickAsync(app);
            }
            return;
        }

        if (!state.active || state.type != type) {
            Log.i(TAG, "manualVpn: VPN не активен, команда не отправлена");
            return;
        }
        if (!stop(app, type)) {
            return;
        }
        boolean stopped = waitUntil(new Condition() {
            @Override
            public boolean isTrue() {
                return NetworkUtils.detectVpn(app).type != type;
            }
        }, 8000L);
        if (!stopped && type == VpnType.FREETURN) {
            fail(app, "Не удалось отключить FreeTurn. Разрешите «Поверх других"
                    + " приложений», чтобы управлять им из фона.", NetworkUtils.PKG_FREETURN);
        }
    }

    // ---------------------------------------------------------------------

    private static void apply(Context context, String reason, boolean manual) {
        Prefs prefs = new Prefs(context);
        Log.i(TAG, "apply: reason=" + reason + ", manual=" + manual
                + ", auto=" + prefs.isAutoEnabled());

        if (!manual && !prefs.isAutoEnabled()) {
            Log.i(TAG, "apply: автопереключение выключено, пропуск");
            return;
        }

        NetKind kind = NetworkUtils.currentKind(context);
        if (kind == NetKind.OTHER || kind == NetKind.NONE) {
            // Ethernet/нет сети — не успех и не ошибка: прошлый результат не трогаем.
            String status = "Нет сети — ожидание";
            Log.i(TAG, "apply: " + status + " (" + NetworkUtils.kindLabel(kind) + ")");
            prefs.recordNeutral(status);
            if (prefs.isExitManageEnabled()) {
                ExitNodeController.onNetworkChangedAsync(context);
            }
            Notifications.updateMonitor(context);
            return;
        }

        // Wi-Fi: доверенная пара SSID+BSSID выключает VPN, незнакомая — Tailscale.
        // Мобильная сеть: FreeTurn. UNBOUND/MISMATCH обрабатываются как
        // незнакомая Wi-Fi: VPN не отключается, нужен Tailscale + exit node.
        NetworkUtils.WifiAccess access = kind == NetKind.WIFI
                ? NetworkUtils.currentWifiAccess(context) : null;
        if (kind == NetKind.WIFI && (access == null || access.ssid == null)) {
            Log.i(TAG, "apply: SSID недоступен (" + NetworkUtils.ssidUnavailableReason(context)
                    + "), сеть считается незнакомой");
        }
        boolean trusted = access != null && access.trust == Logic.Trust.TRUSTED;
        if (kind == NetKind.WIFI) {
            Log.d(TAG, "apply: Wi-Fi trust="
                    + (access == null ? Logic.Trust.NONE : access.trust));
        }
        VpnType target = Logic.targetFor(kind, trusted);

        // Правило exit node не зависит от auto: на trusted/mobile его применяет
        // эта же сверка, незнакомую Wi-Fi обрабатывает ensureForWifi ниже.
        if (prefs.isExitManageEnabled() && target != VpnType.TAILSCALE) {
            ExitNodeController.onNetworkChangedAsync(context);
        }

        VpnState state = NetworkUtils.detectVpn(context);

        if (target != VpnType.NONE) {
            String targetPkg = packageOf(target);
            if (!NetworkUtils.isInstalled(context, targetPkg)) {
                fail(context, label(target) + " не установлен", targetPkg);
                return;
            }
        }

        if (target == VpnType.NONE) {
            applyTrustedWifi(context, state, access);
        } else if (target == VpnType.TAILSCALE) {
            applyUntrustedWifi(context, state, access);
        } else {
            applyMobile(context, state);
        }
    }

    /** Доверенная Wi-Fi: любой активный VPN должен быть выключен. */
    private static void applyTrustedWifi(Context context, VpnState state,
                                         NetworkUtils.WifiAccess access) {
        Log.d(TAG, "apply: доверенная Wi-Fi, trust="
                + (access == null ? Logic.Trust.NONE : access.trust));
        if (state.active && state.type == VpnType.OTHER) {
            fail(context, otherVpnMessage(state), state.ownerPackage);
            return;
        }
        if (state.active && state.type == VpnType.TAILSCALE) {
            record(context, "Отключаю Tailscale", true, null);
            stop(context, VpnType.TAILSCALE);
            boolean stopped = waitUntil(new Condition() {
                @Override
                public boolean isTrue() {
                    return NetworkUtils.detectVpn(context).type != VpnType.TAILSCALE;
                }
            }, 8000L);
            if (!stopped) {
                fail(context, "Не удалось отключить Tailscale", NetworkUtils.PKG_TAILSCALE);
                return;
            }
        } else if (state.active && state.type == VpnType.FREETURN) {
            record(context, "Отключаю FreeTurn", true, null);
            if (!stopFreeturnAndWait(context)) {
                return;
            }
        }

        state = NetworkUtils.detectVpn(context);
        if (state.active) {
            if (state.type == VpnType.OTHER) {
                fail(context, otherVpnMessage(state), state.ownerPackage);
            } else {
                fail(context, "Не удалось отключить " + label(state.type),
                        packageOf(state.type));
            }
            return;
        }
        record(context, "Доверенная Wi-Fi • VPN выключен", true, null);
    }

    /** Незнакомая Wi-Fi (или SSID/BSSID недоступен): Tailscale + exit node. */
    private static void applyUntrustedWifi(Context context, VpnState state,
                                           NetworkUtils.WifiAccess access) {
        Log.d(TAG, "apply: незнакомая Wi-Fi, trust="
                + (access == null ? Logic.Trust.NONE : access.trust));
        if (state.active && state.type == VpnType.OTHER) {
            fail(context, otherVpnMessage(state), state.ownerPackage);
            return;
        }
        if (state.active && state.type == VpnType.TAILSCALE) {
            record(context, "Wi-Fi • Tailscale уже подключён", true, null);
            ExitNodeController.ensureForWifi(context);
            return;
        }
        if (state.active && state.type == VpnType.FREETURN) {
            record(context, "Отключаю FreeTurn", true, null);
            if (!stopFreeturnAndWait(context)) {
                return;
            }
            state = NetworkUtils.detectVpn(context);
            if (state.active) {
                if (state.type == VpnType.OTHER) {
                    fail(context, otherVpnMessage(state), state.ownerPackage);
                } else {
                    fail(context, "Не удалось отключить " + label(state.type),
                            packageOf(state.type));
                }
                return;
            }
        }

        record(context, "Подключаю Tailscale", true, null);
        start(context, VpnType.TAILSCALE);

        boolean appeared = waitUntil(new Condition() {
            @Override
            public boolean isTrue() {
                return NetworkUtils.detectVpn(context).active;
            }
        }, 15000L);

        // Tailscale иногда поднимается с задержкой — одна повторная попытка.
        if (!appeared) {
            Log.i(TAG, "apply: Tailscale не появился, повторная попытка");
            start(context, VpnType.TAILSCALE);
            appeared = waitUntil(new Condition() {
                @Override
                public boolean isTrue() {
                    return NetworkUtils.detectVpn(context).active;
                }
            }, 12000L);
        }

        state = NetworkUtils.detectVpn(context);
        if (state.active && state.type == VpnType.OTHER) {
            fail(context, otherVpnMessage(state), state.ownerPackage);
            return;
        }
        if (appeared && state.type == VpnType.TAILSCALE) {
            record(context, "Wi-Fi • Tailscale подключён", true, null);
            ExitNodeController.ensureForWifi(context);
            return;
        }
        fail(context, "Tailscale не подключился. Проверьте VPN-разрешение"
                + " и вход в аккаунт.", NetworkUtils.PKG_TAILSCALE);
    }

    /** Мобильная сеть: FreeTurn. */
    private static void applyMobile(Context context, VpnState state) {
        if (state.active && state.type == VpnType.FREETURN) {
            record(context, "Моб. сеть • FreeTurn уже подключён", true, null);
            return;
        }
        if (state.active && state.type == VpnType.OTHER) {
            fail(context, otherVpnMessage(state), state.ownerPackage);
            return;
        }
        if (state.active && state.type == VpnType.TAILSCALE) {
            record(context, "Отключаю Tailscale", true, null);
            stop(context, VpnType.TAILSCALE);
            boolean stopped = waitUntil(new Condition() {
                @Override
                public boolean isTrue() {
                    return NetworkUtils.detectVpn(context).type != VpnType.TAILSCALE;
                }
            }, 8000L);
            if (!stopped) {
                fail(context, "Не удалось отключить Tailscale", NetworkUtils.PKG_TAILSCALE);
                return;
            }
            state = NetworkUtils.detectVpn(context);
            if (state.active) {
                if (state.type == VpnType.OTHER) {
                    fail(context, otherVpnMessage(state), state.ownerPackage);
                } else {
                    fail(context, "Другой VPN занял слот: " + NetworkUtils.vpnLabel(state),
                            state.ownerPackage);
                }
                return;
            }
        }

        record(context, "Подключаю FreeTurn", true, null);
        if (!start(context, VpnType.FREETURN)) {
            // start() уже записал причину: выключено внешнее управление,
            // показано уведомление для фонового запуска или команда не ушла.
            return;
        }

        boolean appeared = waitUntil(new Condition() {
            @Override
            public boolean isTrue() {
                return NetworkUtils.detectVpn(context).active;
            }
        }, 20000L);

        state = NetworkUtils.detectVpn(context);
        if (state.active && state.type == VpnType.OTHER) {
            // Чужой VPN не считается успехом FreeTurn: не очищаем ошибку.
            fail(context, otherVpnMessage(state), state.ownerPackage);
            return;
        }
        if (appeared && state.type == VpnType.FREETURN) {
            record(context, "Моб. сеть • FreeTurn подключён", true, null);
            return;
        }
        fail(context, "FreeTurn не запустился. Проверьте VPN-разрешение,"
                + " «Внешнее управление» и разрешение «Поверх других приложений».",
                NetworkUtils.PKG_FREETURN);
    }

    /**
     * true — команда отправлена и есть смысл ждать появления VPN. false —
     * start() уже записал ошибку или показал уведомление для пользователя.
     */
    private static boolean start(Context context, VpnType type) {
        if (type == VpnType.TAILSCALE) {
            send(context, ACTION_TS_CONNECT, NetworkUtils.PKG_TAILSCALE);
            return true;
        }
        if (type != VpnType.FREETURN) {
            return false;
        }
        if (!NetworkUtils.isInstalled(context, NetworkUtils.PKG_FREETURN)) {
            fail(context, "FreeTurn не установлен", NetworkUtils.PKG_FREETURN);
            return false;
        }
        if (!isFreeturnExternalControlEnabled(context)) {
            failFreeturnExternalControl(context);
            return false;
        }
        if (!canStartFromBackground(context)) {
            if (!Notifications.alertsEnabled(context)) {
                fail(context, "Разрешите уведомления или «Поверх других приложений»,"
                        + " чтобы запускать FreeTurn из фона.", NetworkUtils.PKG_FREETURN);
                return false;
            }
            Notifications.showFreeturnStartPrompt(context);
            new Prefs(context).recordNeutral(
                    "FreeTurn: нажмите уведомление, чтобы разрешить запуск");
            Notifications.updateMonitor(context);
            Log.i(TAG, "start FreeTurn: фон запрещён, показано уведомление");
            return false;
        }
        if (!sendFreeturn(context, ACTION_FT_START)) {
            fail(context, "Не удалось отправить команду запуска FreeTurn",
                    NetworkUtils.PKG_FREETURN);
            return false;
        }
        return true;
    }

    private static boolean stop(Context context, VpnType type) {
        if (type == VpnType.TAILSCALE) {
            VpnState state = NetworkUtils.detectVpn(context);
            if (!state.active || state.type != VpnType.TAILSCALE) {
                Log.i(TAG, "stop Tailscale: Tailscale не активен, команда не отправлена");
                return false;
            }
            send(context, ACTION_TS_DISCONNECT, NetworkUtils.PKG_TAILSCALE);
            return true;
        }
        if (type == VpnType.FREETURN) {
            VpnState state = NetworkUtils.detectVpn(context);
            if (!state.active || state.type != VpnType.FREETURN) {
                Log.i(TAG, "stop FreeTurn: FreeTurn не активен, команда не отправлена");
                return false;
            }
            if (!isFreeturnExternalControlEnabled(context)) {
                failFreeturnExternalControl(context);
                return false;
            }
            if (!canStartFromBackground(context)) {
                // STOP тоже идёт через activity: без «Поверх других приложений»
                // система может не дать запустить её из фона. Пробуем один раз,
                // ожидание и понятная ошибка — в stopFreeturnAndWait().
                Log.w(TAG, "stop FreeTurn: фоновый запуск запрещён, activity может"
                        + " не открыться");
            }
            return sendFreeturn(context, ACTION_FT_STOP);
        }
        return false;
    }

    /**
     * Останавливает FreeTurn и ждёт исчезновения VPN. Ошибку записывает сам,
     * поэтому вызывающему достаточно вернуться при false.
     */
    private static boolean stopFreeturnAndWait(Context context) {
        VpnState state = NetworkUtils.detectVpn(context);
        if (!state.active || state.type != VpnType.FREETURN) {
            return true;
        }
        if (!stop(context, VpnType.FREETURN)) {
            return false;
        }
        boolean stopped = waitUntil(new Condition() {
            @Override
            public boolean isTrue() {
                return NetworkUtils.detectVpn(context).type != VpnType.FREETURN;
            }
        }, 8000L);
        if (!stopped) {
            fail(context, "Не удалось отключить FreeTurn. Проверьте VPN-разрешение"
                    + " и разрешение «Поверх других приложений».", NetworkUtils.PKG_FREETURN);
            return false;
        }
        return true;
    }

    /**
     * Явный intent к activity-alias FreeTurn. setComponent, а не setPackage:
     * START/STOP принимает только ProxyShortcutActivity, а не trampoline.
     */
    static Intent freeturnIntent(String action) {
        Intent intent = new Intent(action);
        intent.setComponent(new ComponentName(NetworkUtils.PKG_FREETURN, FT_ENTRY_CLASS));
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        return intent;
    }

    /** Включено ли в FreeTurn «Внешнее управление» (activity-alias). */
    static boolean isFreeturnExternalControlEnabled(Context context) {
        if (context == null) {
            return false;
        }
        try {
            return context.getPackageManager().getComponentEnabledSetting(
                    new ComponentName(NetworkUtils.PKG_FREETURN, FT_ENTRY_CLASS))
                    == PackageManager.COMPONENT_ENABLED_STATE_ENABLED;
        } catch (Throwable t) {
            Log.d(TAG, "FreeTurn: не удалось прочитать состояние компонента: " + t);
            return false;
        }
    }

    /**
     * Разрешён ли запуск activity из фона. На Android 10+ без
     * SYSTEM_ALERT_WINDOW система блокирует его, даже если у приложения есть
     * foreground-сервис.
     */
    private static boolean canStartFromBackground(Context context) {
        boolean overlayGranted;
        try {
            overlayGranted = Settings.canDrawOverlays(context);
        } catch (Throwable t) {
            overlayGranted = false;
        }
        return Logic.canStartActivityInBackground(overlayGranted, Build.VERSION.SDK_INT);
    }

    private static boolean sendFreeturn(Context context, String action) {
        try {
            context.startActivity(freeturnIntent(action));
            Log.i(TAG, "FreeTurn: отправлен " + action);
            return true;
        } catch (Throwable t) {
            Log.e(TAG, "FreeTurn: не удалось отправить " + action, t);
            return false;
        }
    }

    /** Понятная ошибка, когда в FreeTurn выключено «Внешнее управление». */
    private static void failFreeturnExternalControl(Context context) {
        String message = "Включите «Внешнее управление» в FreeTurn";
        new Prefs(context).record(message, false, message);
        Log.i(TAG, "FAIL: " + message);
        Notifications.updateMonitor(context);
        Notifications.showFreeturnExternalControlError(context, message);
    }

    private static String otherVpnMessage(VpnState state) {
        return "Активен другой VPN"
                + (state == null || state.ownerPackage == null
                ? "" : " (" + state.ownerPackage + ")")
                + ". Отключите его вручную.";
    }

    private static void send(Context context, String action, String pkg) {
        try {
            Intent intent = new Intent(action);
            intent.setPackage(pkg);
            context.sendBroadcast(intent);
            Log.d(TAG, "broadcast: " + action + " -> " + pkg);
        } catch (SecurityException e) {
            Log.e(TAG, "broadcast запрещён: " + action + " -> " + pkg, e);
        } catch (Throwable t) {
            Log.e(TAG, "broadcast failed: " + action + " -> " + pkg, t);
        }
    }

    private static boolean waitUntil(Condition condition, long timeoutMs) {
        long start = SystemClock.elapsedRealtime();
        while (SystemClock.elapsedRealtime() - start < timeoutMs) {
            try {
                if (condition.isTrue()) {
                    return true;
                }
            } catch (Throwable t) {
                Log.d(TAG, "waitUntil: проверка состояния: " + t);
            }
            try {
                Thread.sleep(POLL_INTERVAL_MS);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                return false;
            }
        }
        try {
            return condition.isTrue();
        } catch (Throwable t) {
            return false;
        }
    }

    private static void record(Context context, String status, boolean ok, String error) {
        new Prefs(context).record(status, ok, error);
        if (ok) {
            // Успешное действие снимает старое уведомление об ошибке.
            Notifications.clearError(context, Notifications.ERROR_SOURCE_VPN);
            Log.i(TAG, "OK: " + status);
        } else {
            Log.i(TAG, "FAIL: " + status);
        }
        Notifications.updateMonitor(context);
    }

    private static void fail(Context context, String message, String targetPackage) {
        new Prefs(context).record(message, false, message);
        String logMessage = targetPackage == null || message == null
                ? message
                : message.replace(targetPackage, Logic.maskHost(targetPackage));
        Log.d(TAG, "FAIL: " + logMessage);
        Notifications.updateMonitor(context);
        Notifications.showError(context, message, targetPackage,
                Notifications.ERROR_SOURCE_VPN);
    }

    private static String packageOf(VpnType type) {
        if (type == VpnType.TAILSCALE) {
            return NetworkUtils.PKG_TAILSCALE;
        }
        if (type == VpnType.FREETURN) {
            return NetworkUtils.PKG_FREETURN;
        }
        return null;
    }

    private static String label(VpnType type) {
        return NetworkUtils.vpnLabel(type);
    }
}
