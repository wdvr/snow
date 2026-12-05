import SwiftUI

struct ResortListView: View {
    @EnvironmentObject private var store: WatchStore

    var body: some View {
        NavigationStack {
            content
                .navigationTitle("Powder Chaser")
                .navigationDestination(for: String.self) { resortId in
                    if let payload = store.payload,
                       let resort = payload.resorts.first(where: { $0.resortId == resortId }) {
                        ResortDetailView(resort: resort, units: payload.units)
                    }
                }
        }
        .task { await store.refresh() }
    }

    @ViewBuilder
    private var content: some View {
        if let payload = store.payload, !payload.rankedResorts.isEmpty {
            List {
                ForEach(payload.rankedResorts) { resort in
                    NavigationLink(value: resort.resortId) {
                        ResortRow(resort: resort, units: payload.units)
                    }
                }
                Section {
                    StatusFooter(
                        updatedAt: payload.resorts.compactMap(\.updatedAt).max(),
                        isRefreshing: store.isRefreshing,
                        lastRefreshFailed: store.lastRefreshFailed
                    )
                }
            }
            .refreshable { await store.refresh() }
        } else {
            VStack(spacing: 8) {
                Image(systemName: "heart")
                    .font(.title2)
                    .foregroundStyle(.secondary)
                Text("No favorites yet")
                    .font(.headline)
                Text("Favorite resorts in Powder Chaser on your iPhone to see them here.")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
            }
            .padding()
        }
    }
}

private struct ResortRow: View {
    let resort: WatchResortSnapshot
    let units: WatchUnits

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: resort.snowQuality.icon)
                .foregroundStyle(resort.snowQuality.color)
                .frame(width: 22)
            VStack(alignment: .leading, spacing: 2) {
                Text(resort.name)
                    .font(.headline)
                    .lineLimit(1)
                HStack(spacing: 6) {
                    Text(resort.snowQuality.displayName)
                        .foregroundStyle(resort.snowQuality.color)
                    Text(units.snow(resort.freshSnowCm))
                    Text(units.temperature(resort.temperatureC))
                    if WatchSnapshotStore.isStale(resort) {
                        Image(systemName: "clock.badge.exclamationmark")
                            .foregroundStyle(.secondary)
                            .accessibilityLabel("Old data")
                    }
                }
                .font(.caption2)
                .lineLimit(1)
            }
        }
        .accessibilityElement(children: .combine)
    }
}

private struct StatusFooter: View {
    let updatedAt: Date?
    let isRefreshing: Bool
    let lastRefreshFailed: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            if isRefreshing {
                Label("Updating", systemImage: "arrow.clockwise")
            } else if let updatedAt {
                Text("Updated \(updatedAt, format: .relative(presentation: .named))")
            }
            if lastRefreshFailed {
                Label("Offline: showing saved conditions", systemImage: "wifi.slash")
            }
        }
        .font(.caption2)
        .foregroundStyle(.secondary)
        .listRowBackground(Color.clear)
    }
}
