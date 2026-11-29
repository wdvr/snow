import Foundation
import Sentry

/// Crash + performance telemetry to the owner's SELF-HOSTED GlitchTip
/// (open source, Sentry-protocol). Ingest is public at crash.thelittleone.rocks
/// (only Sentry ingest paths pass); the dashboard stays private on the home
/// server. No hosted Sentry, no per-event cost.
///
/// The DSN comes from Info.plist `SnowGlitchTipDSN`, fed by the build setting
/// SNOW_GLITCHTIP_DSN (ios/Config/Base.xcconfig), whose real value lives only
/// in the git-ignored ios/Config/GlitchTip.local.xcconfig that the ship
/// pipeline writes. Empty DSN = telemetry fully off, the app builds and runs
/// unchanged. This sits alongside (does not replace) Firebase Crashlytics.
enum CrashTracking {
    private static var started = false

    static func start() {
        guard !started else { return }
        started = true
        guard let dsn = Bundle.main.object(forInfoDictionaryKey: "SnowGlitchTipDSN") as? String,
              dsn.hasPrefix("http") else {
            print("[Snow] telemetry: no GlitchTip DSN configured, disabled")
            return
        }
        let build = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "?"
        SentrySDK.start { o in
            o.dsn = dsn
            o.releaseName = "powder-chaser@\(build)"
            o.environment = Self.environmentName
            o.sendDefaultPii = false
            o.tracesSampleRate = 1.0
            o.enableAutoPerformanceTracing = true
            o.enableAppHangTracking = true
            o.enableAutoBreadcrumbTracking = true
            // attachScreenshot / attachViewHierarchy: intentionally NOT set.
            // They do not exist on Options in sentry-cocoa 8.58.4 (the twin's
            // build failed on them); both are opt-in and default off in the
            // SDK, so screenshots / view hierarchy stay off for privacy.
        }
        breadcrumb(category: "app", message: "telemetry started", data: ["release": "powder-chaser@\(build)"])
        maybeFireTestSignals()
    }

    private static var environmentName: String {
        #if DEBUG
        return "development"
        #else
        if Bundle.main.appStoreReceiptURL?.lastPathComponent == "sandboxReceipt" { return "testflight" }
        return "production"
        #endif
    }

    /// Namespaced breadcrumb for the interactions that matter
    /// (snow.resort, snow.verdict, snow.refresh). Resort ids/names only:
    /// no user location, no personal data.
    static func breadcrumb(category: String, message: String, data: [String: Any] = [:]) {
        guard started else { return }
        let crumb = Breadcrumb(level: .info, category: category)
        crumb.message = message
        crumb.data = data
        SentrySDK.addBreadcrumb(crumb)
    }

    /// Debug-only proof path (never on in normal use):
    ///   -SnowTestSignals  fires breadcrumbs, one performance transaction
    ///                     ("snow.test.transaction") with a child span, and a
    ///                     captured test message, after ~3 s.
    ///   -SnowTestCrash    the same, then a deliberate fatalError ~1.5 s later;
    ///                     the crash event is uploaded by the SDK on the NEXT
    ///                     launch, like a real crash.
    private static func maybeFireTestSignals() {
        let args = ProcessInfo.processInfo.arguments
        let signals = args.contains("-SnowTestSignals") || args.contains("-SnowTestCrash")
        guard signals else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 3) {
            breadcrumb(category: "app", message: "test signals firing (launch argument)")
            breadcrumb(category: "snow.resort", message: "resort selected", data: ["id": "test", "name": "Test Resort"])
            let tx = SentrySDK.startTransaction(name: "snow.test.transaction", operation: "test")
            let span = tx.startChild(operation: "test.work", description: "simulated verdict computation")
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) {
                span.finish()
                tx.finish()
                SentrySDK.capture(message: "Powder Chaser telemetry test message (deliberate)")
                if args.contains("-SnowTestCrash") {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
                        fatalError("Powder Chaser test crash (deliberate, -SnowTestCrash)")
                    }
                }
            }
        }
    }
}
