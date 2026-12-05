import SwiftUI

extension WatchSnowQuality {
    var color: Color {
        switch self {
        case .champagnePowder: return Color(red: 0.45, green: 0.55, blue: 1.0)
        case .powderDay: return Color(red: 0.3, green: 0.55, blue: 1.0)
        case .excellent: return Color(red: 0.0, green: 0.75, blue: 0.45)
        case .great: return .green
        case .good: return Color(red: 0.5, green: 0.8, blue: 0.35)
        case .decent: return .yellow
        case .mediocre: return .orange
        case .poor: return Color(red: 0.9, green: 0.4, blue: 0.15)
        case .bad: return .red
        case .horrible: return Color(white: 0.75)
        case .outOfSeason: return Color(white: 0.6)
        case .unknown: return .gray
        }
    }
}
