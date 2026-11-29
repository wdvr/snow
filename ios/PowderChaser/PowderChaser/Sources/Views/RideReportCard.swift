import SwiftUI

/// "How it Rides" card + weather alert banners + 7-day outlook.
///
/// This is home-resort depth: it lives on the resort detail page (the page a
/// user opens for a resort they track), not in discovery lists. Data comes
/// from GET /api/v1/resorts/{id}/ride-report; everything shown is derived
/// from Powder Chaser's own freeze-thaw analytics and forecast, with wind and
/// freezing-level notes phrased as weather, never as lift-status claims.
struct RideReportCard: View {
    let resortId: String
    @State private var response: RideReportResponse?

    var body: some View {
        Group {
            if let response {
                VStack(alignment: .leading, spacing: 16) {
                    if !response.alerts.isEmpty {
                        alertsView(response.alerts)
                    }
                    if let report = response.rideReport {
                        howItRidesView(report)
                    }
                    if !response.outlook.isEmpty {
                        outlookView(response.outlook)
                    }
                }
            }
        }
        .task {
            guard response == nil else { return }
            response = try? await APIClient.shared.getRideReport(for: resortId)
        }
    }

    // MARK: - Alerts

    private func alertsView(_ alerts: [RideReportAlert]) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(alerts) { alert in
                HStack(alignment: .top, spacing: 8) {
                    Image(systemName: alert.systemImage)
                        .foregroundStyle(.orange)
                    Text(alert.text)
                        .font(.subheadline)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .padding(10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.orange.opacity(0.12))
                .clipShape(RoundedRectangle(cornerRadius: 10))
            }
        }
    }

    // MARK: - How it Rides

    private func howItRidesView(_ report: RideReport) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("How it Rides")
                    .font(.headline)
                Spacer()
                Text(report.surface.label)
                    .font(.subheadline)
                    .fontWeight(.semibold)
                    .foregroundStyle(.blue)
            }

            surfaceRail(report.surface)

            Text(report.verdict)
                .font(.subheadline)
                .fixedSize(horizontal: false, vertical: true)

            factorChips(report.factors)
        }
        .padding()
        .cardStyle()
    }

    private func surfaceRail(_ surface: SurfaceInfo) -> some View {
        VStack(spacing: 4) {
            HStack(spacing: 3) {
                ForEach(SurfaceInfo.railStops, id: \.key) { stop in
                    RoundedRectangle(cornerRadius: 3)
                        .fill(stop.key == surface.key ? Color.blue : Color.secondary.opacity(0.25))
                        .frame(height: 8)
                }
            }
            HStack {
                Text("Powder")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                Spacer()
                Text("Icy · Wet")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Surface: \(surface.label)")
    }

    private struct FactorChip: Identifiable {
        let title: String
        let value: String
        var id: String { title }
    }

    private func factorChips(_ factors: RideFactors) -> some View {
        let chips: [FactorChip] = [
            factors.freshNonRefrozenCm.map { FactorChip(title: "Fresh (no refreeze)", value: fmtCm($0)) },
            factors.snowDepthCm.map { FactorChip(title: "Base depth", value: fmtCm($0)) },
            factors.hoursSinceFreezeThaw.map { FactorChip(title: "Last thaw-freeze", value: fmtHours($0)) },
            factors.windGustKmh.map { FactorChip(title: "Gusts", value: "\(Int($0.rounded())) km/h") },
        ].compactMap { $0 }

        return Group {
            if !chips.isEmpty {
                LazyVGrid(
                    columns: [GridItem(.adaptive(minimum: 130), alignment: .leading)],
                    alignment: .leading, spacing: 6
                ) {
                    ForEach(chips) { chip in
                        HStack(spacing: 4) {
                            Text(chip.title).foregroundStyle(.secondary)
                            Text(chip.value).fontWeight(.medium)
                        }
                        .font(.caption)
                    }
                }
            }
        }
    }

    // MARK: - Outlook

    private func outlookView(_ days: [OutlookDay]) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Outlook")
                .font(.headline)

            if let tomorrow = days.dropFirst().first ?? days.first {
                tomorrowSplit(tomorrow)
            }

            VStack(spacing: 8) {
                ForEach(days) { day in
                    outlookRow(day)
                }
            }
        }
        .padding()
        .cardStyle()
    }

    /// Tonight + Daytime = Total for the next full ski day.
    private func tomorrowSplit(_ day: OutlookDay) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("\(weekdayLabel(day.date)) snow split")
                .font(.subheadline)
                .fontWeight(.semibold)
            HStack(spacing: 12) {
                splitBlock(title: "Tonight", cm: day.overnightCm, symbol: "moon.fill")
                Image(systemName: "plus")
                    .foregroundStyle(.secondary)
                splitBlock(title: "Daytime", cm: day.daytimeCm, symbol: "sun.max.fill")
                Image(systemName: "equal")
                    .foregroundStyle(.secondary)
                splitBlock(title: "Total", cm: day.totalCm, symbol: "snowflake")
            }
            .font(.subheadline)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.blue.opacity(0.08))
        .clipShape(RoundedRectangle(cornerRadius: 10))
    }

    private func splitBlock(title: String, cm: Double, symbol: String) -> some View {
        VStack(spacing: 2) {
            Image(systemName: symbol)
                .foregroundStyle(.blue)
            Text(fmtCm(cm))
                .fontWeight(.semibold)
            Text(title)
                .font(.caption2)
                .foregroundStyle(.secondary)
        }
    }

    private func outlookRow(_ day: OutlookDay) -> some View {
        let maxTotal = 20.0
        return HStack(spacing: 10) {
            Text(weekdayLabel(day.date))
                .font(.caption)
                .fontWeight(.medium)
                .frame(width: 36, alignment: .leading)

            Image(systemName: day.conditionSymbol)
                .foregroundStyle(.blue)
                .frame(width: 18)

            // Stacked bar: overnight (dark) + daytime (light).
            GeometryReader { geo in
                HStack(spacing: 0) {
                    Rectangle()
                        .fill(Color.blue)
                        .frame(width: geo.size.width * min(day.overnightCm / maxTotal, 1))
                    Rectangle()
                        .fill(Color.blue.opacity(0.35))
                        .frame(width: geo.size.width * min(day.daytimeCm / maxTotal, 1))
                    Spacer(minLength: 0)
                }
            }
            .frame(height: 10)
            .background(Color.secondary.opacity(0.15))
            .clipShape(RoundedRectangle(cornerRadius: 3))

            Text(fmtCm(day.totalCm))
                .font(.caption)
                .fontWeight(.semibold)
                .frame(width: 52, alignment: .trailing)

            if let lo = day.tempMinC, let hi = day.tempMaxC {
                Text("\(Int(lo.rounded()))°/\(Int(hi.rounded()))°")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .frame(width: 52, alignment: .trailing)
            }

            if let gust = day.gustMaxKmh, gust >= 50 {
                Image(systemName: "wind")
                    .font(.caption2)
                    .foregroundStyle(.orange)
            }
        }
        .accessibilityElement(children: .combine)
    }

    // MARK: - Formatting

    private func fmtCm(_ cm: Double) -> String {
        if cm >= 10 { return String(format: "%.0f cm", cm) }
        return String(format: "%.1f cm", cm).replacingOccurrences(of: ".0 cm", with: " cm")
    }

    private func fmtHours(_ hours: Double) -> String {
        if hours < 24 { return "\(Int(hours.rounded()))h ago" }
        return "\(Int((hours / 24).rounded()))d ago"
    }

    private func weekdayLabel(_ isoDate: String) -> String {
        let formatter = DateFormatter()
        formatter.dateFormat = "yyyy-MM-dd"
        guard let date = formatter.date(from: isoDate) else { return isoDate }
        formatter.dateFormat = "EEE"
        return formatter.string(from: date)
    }
}

/// Glanceable 7-day snowfall strip for discovery list rows: one mini bar per
/// day plus the week total. Deliberately shallow: depth lives on the resort
/// page, this only helps a user spot where the snow is falling this week.
struct WeekStripView: View {
    let strip: WeekStrip

    var body: some View {
        HStack(alignment: .bottom, spacing: 8) {
            HStack(alignment: .bottom, spacing: 3) {
                ForEach(strip.days) { day in
                    VStack(spacing: 1) {
                        if day.isRain {
                            Image(systemName: "cloud.rain.fill")
                                .font(.system(size: 7))
                                .foregroundStyle(.cyan)
                        }
                        RoundedRectangle(cornerRadius: 1.5)
                            .fill(day.snowfallCm > 0 ? Color.blue : Color.secondary.opacity(0.3))
                            .frame(width: 9, height: barHeight(day.snowfallCm))
                    }
                }
            }
            Text("7d: \(fmtTotal(strip.totalCm))")
                .font(.caption)
                .fontWeight(.medium)
                .foregroundStyle(.secondary)
            Spacer()
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Next 7 days snowfall total \(fmtTotal(strip.totalCm))")
    }

    private func barHeight(_ cm: Double) -> CGFloat {
        let maxCm = max(strip.days.map(\.snowfallCm).max() ?? 1, 1)
        return CGFloat(4 + (cm / maxCm) * 14)
    }

    private func fmtTotal(_ cm: Double) -> String {
        String(format: "%.0f cm", cm)
    }
}
