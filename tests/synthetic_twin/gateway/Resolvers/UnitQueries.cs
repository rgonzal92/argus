namespace Atlas.Gateway.Resolvers;

[ExtendObjectType("Query")]
public class UnitQueries
{
    public Task<IReadOnlyList<Unit>> GetUnitsAsync(string organizationId, string? search, [Service] DeviceServiceClient devices)
        => devices.ListUnitsAsync(organizationId, search);

    public Task<Unit?> GetUnit(string id, [Service] DeviceServiceClient devices) => devices.GetUnitAsync(id);

    public Task<ZoneReportStats> GetZoneReportStatsAsync(string organizationId, [Service] DeviceServiceClient devices)
        => devices.GetZoneReportStatsAsync(organizationId);
}
