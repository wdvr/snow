import Combine
import Foundation
import WatchConnectivity
import os.log

private let watchSyncLog = Logger(subsystem: "com.snowtracker.app", category: "WatchSync")

/// Sends favorites, their names, the unit preferences and the conditions the
/// phone already has to the Apple Watch app. The watch refreshes conditions
/// itself from the API, so this only needs to run when something changes.
@MainActor
final class WatchSyncService: NSObject {
    static let shared = WatchSyncService()

    private var cancellable: AnyCancellable?
    private var lastSent: WatchSyncPayload?
    private let latestContext = LatestContext()

    func start(conditions: SnowConditionsManager, preferences: UserPreferencesManager) {
        guard WCSession.isSupported(), cancellable == nil else { return }
        let session = WCSession.default
        session.delegate = self
        session.activate()

        cancellable = Publishers.CombineLatest4(
            conditions.$resorts,
            conditions.$snowQualitySummaries,
            preferences.$favoriteResorts,
            preferences.$preferredUnits
        )
        .debounce(for: .seconds(1), scheduler: RunLoop.main)
        .sink { [weak self] resorts, summaries, favorites, units in
            // Wait for the resort catalog so the watch gets names, not ids.
            if !favorites.isEmpty && resorts.isEmpty { return }
            self?.send(Self.makePayload(
                favoriteIds: favorites,
                resorts: resorts,
                summaries: summaries,
                units: units,
                apiBaseURL: AppConfiguration.shared.apiBaseURL.absoluteString
            ))
        }
    }

    /// Builds what the watch shows. Values come straight from the backend
    /// summary: a missing value stays missing and the quality is the
    /// backend's verdict, so the watch never decides "no snow" on its own.
    static func makePayload(
        favoriteIds: Set<String>,
        resorts: [Resort],
        summaries: [String: SnowQualitySummaryLight],
        units: UnitPreferences,
        apiBaseURL: String? = nil,
        now: Date = Date()
    ) -> WatchSyncPayload {
        let resortsById = Dictionary(resorts.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        let ids = favoriteIds.sorted()
        let snapshots: [WatchResortSnapshot] = ids.compactMap { id in
            let summary = summaries[id]
            // Without the catalog entry or a summary there is no name to show.
            guard resortsById[id] != nil || summary != nil else { return nil }
            return WatchResortSnapshot(
                resortId: id,
                name: resortsById[id]?.name ?? id,
                location: resortsById[id]?.displayLocation ?? "",
                quality: summary?.overallQuality ?? WatchSnowQuality.unknown.rawValue,
                snowScore: summary?.snowScore,
                temperatureC: summary?.temperatureC,
                freshSnowCm: summary?.snowfallFreshCm,
                snowDepthCm: summary?.snowDepthCm,
                predictedSnow48hCm: summary?.predictedSnow48hCm,
                updatedAt: WatchDateParsing.parse(summary?.lastUpdated)
            )
        }
        return WatchSyncPayload(
            favoriteIds: ids,
            resorts: snapshots,
            units: WatchUnits(
                fahrenheit: units.temperature == .fahrenheit,
                inches: units.snowDepth == .inches
            ),
            sentAt: now,
            apiBaseURL: apiBaseURL
        )
    }

    private func send(_ payload: WatchSyncPayload) {
        guard let context = try? payload.applicationContext() else { return }
        latestContext.set(context)

        let session = WCSession.default
        guard session.activationState == .activated, session.isPaired, session.isWatchAppInstalled else { return }
        if let lastSent, lastSent.hasSameContent(as: payload) { return }
        do {
            try session.updateApplicationContext(context)
            lastSent = payload
        } catch {
            watchSyncLog.error("updateApplicationContext failed: \(error.localizedDescription)")
        }
    }

    private func resendLatest() {
        lastSent = nil
        guard let context = latestContext.get(),
              let payload = WatchSyncPayload(applicationContext: context) else { return }
        send(payload)
    }
}

extension WatchSyncService: WCSessionDelegate {
    nonisolated func session(_ session: WCSession, activationDidCompleteWith activationState: WCSessionActivationState, error: Error?) {
        if let error {
            watchSyncLog.error("WCSession activation failed: \(error.localizedDescription)")
            return
        }
        Task { @MainActor in self.resendLatest() }
    }

    nonisolated func sessionWatchStateDidChange(_ session: WCSession) {
        Task { @MainActor in self.resendLatest() }
    }

    nonisolated func sessionDidBecomeInactive(_ session: WCSession) {}

    nonisolated func sessionDidDeactivate(_ session: WCSession) {
        // The user switched watches; activate again for the new one.
        WCSession.default.activate()
    }

    /// The watch asks for the payload when it opens and the phone is reachable.
    nonisolated func session(_ session: WCSession, didReceiveMessage message: [String: Any], replyHandler: @escaping ([String: Any]) -> Void) {
        guard message[WatchSyncMessage.requestKey] as? String == WatchSyncMessage.requestSync else {
            replyHandler([:])
            return
        }
        replyHandler(latestContext.get() ?? [:])
    }
}

/// The last encoded payload, readable from the Watch Connectivity delegate queue.
private final class LatestContext: @unchecked Sendable {
    private let lock = NSLock()
    private var context: [String: Any]?

    func set(_ value: [String: Any]) {
        lock.lock()
        context = value
        lock.unlock()
    }

    func get() -> [String: Any]? {
        lock.lock()
        defer { lock.unlock() }
        return context
    }
}
