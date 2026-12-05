import Foundation
import WatchConnectivity
import WidgetKit
import os.log

private let storeLog = Logger(subsystem: "com.snowtracker.app.watch", category: "WatchStore")

/// The watch's state: the last payload from the phone (favorites, names,
/// units, conditions), refreshed from the API when the watch has a connection
/// and kept on disk so it still works without one.
@MainActor
final class WatchStore: NSObject, ObservableObject {
    static let shared = WatchStore()

    @Published private(set) var payload: WatchSyncPayload?
    @Published private(set) var isRefreshing = false
    @Published private(set) var lastRefreshFailed = false

    private let snapshotStore: WatchSnapshotStore
    private let api: WatchConditionsAPI

    init(snapshotStore: WatchSnapshotStore = WatchSnapshotStore(), api: WatchConditionsAPI = WatchConditionsAPI()) {
        self.snapshotStore = snapshotStore
        self.api = api
        self.payload = snapshotStore.load()
        super.init()
    }

    func start() {
        guard WCSession.isSupported() else { return }
        let session = WCSession.default
        if session.delegate == nil {
            session.delegate = self
        }
        if session.activationState == .activated {
            requestSyncFromPhone(session)
        } else {
            session.activate()
        }
    }

    func refresh() async {
        guard let current = payload, !current.favoriteIds.isEmpty, !isRefreshing else { return }
        isRefreshing = true
        defer { isRefreshing = false }
        do {
            let fresh = try await api.fetchConditions(for: current.favoriteIds, apiBaseURL: current.apiBaseURL)
            // The phone may have sent a new payload while the request was in flight.
            apply((payload ?? current).merging(fresh: fresh, at: Date()))
            lastRefreshFailed = false
        } catch {
            storeLog.error("Refresh failed: \(error.localizedDescription)")
            lastRefreshFailed = true
        }
    }

    fileprivate func receive(_ incoming: WatchSyncPayload) {
        apply(incoming.keepingNewerConditions(from: payload))
    }

    private func apply(_ newPayload: WatchSyncPayload) {
        payload = newPayload
        snapshotStore.save(newPayload)
        WidgetCenter.shared.reloadAllTimelines()
    }

    private func requestSyncFromPhone(_ session: WCSession) {
        guard session.isReachable else { return }
        session.sendMessage([WatchSyncMessage.requestKey: WatchSyncMessage.requestSync], replyHandler: { reply in
            guard let incoming = WatchSyncPayload(applicationContext: reply) else { return }
            Task { @MainActor in WatchStore.shared.receive(incoming) }
        }, errorHandler: { error in
            storeLog.info("Sync request not answered: \(error.localizedDescription)")
        })
    }
}

extension WatchStore: WCSessionDelegate {
    nonisolated func session(_ session: WCSession, activationDidCompleteWith activationState: WCSessionActivationState, error: Error?) {
        if let error {
            storeLog.error("WCSession activation failed: \(error.localizedDescription)")
        }
        let incoming = WatchSyncPayload(applicationContext: session.receivedApplicationContext)
        Task { @MainActor in
            if let incoming { self.receive(incoming) }
            self.requestSyncFromPhone(WCSession.default)
        }
    }

    nonisolated func session(_ session: WCSession, didReceiveApplicationContext applicationContext: [String: Any]) {
        guard let incoming = WatchSyncPayload(applicationContext: applicationContext) else { return }
        Task { @MainActor in self.receive(incoming) }
    }
}
