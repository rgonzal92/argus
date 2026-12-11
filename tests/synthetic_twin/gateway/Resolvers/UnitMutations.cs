namespace Atlas.Gateway.Resolvers;

[ExtendObjectType("Mutation")]
public class UnitMutations
{
    private readonly DeviceServiceClient _devices;

    public UnitMutations(DeviceServiceClient devices) => _devices = devices;

    public async Task<UnitCheck> CreateUnitCheckAsync(CreateUnitCheckInput input)
    {
        if (string.IsNullOrWhiteSpace(input.Note)) throw new GraphQLException("a check needs a note");
        return await _devices.CreateUnitCheckAsync(input.UnitId, input.Note);
    }

    public Task<Unit> UpdateUnitSettingsAsync(UnitSettingsInput input)
        => _devices.UpdateUnitSettingsAsync(input.UnitId, input.AirflowLimit, input.FanSpeed);

    [Authorize(Roles = "operator")]
    public Task<DiagnosticsResult> RunUnitDiagnosticsAsync(RunUnitDiagnosticsInput input)
        => _devices.RunUnitDiagnosticsAsync(input.UnitId, input.Depth);

    public Task<bool> DeleteUnitCheckAsync(string id) => _devices.DeleteUnitCheckAsync(id);

    [Authorize(Roles = "admin")]
    public Task<Unit> CreateUnitAsync(CreateUnitInput input) => _devices.CreateUnitAsync(input.OrganizationId, input.Name);

    [Authorize(Roles = "admin")]
    public Task<bool> DeleteUnitAsync(string id) => _devices.DeleteUnitAsync(id);
}
