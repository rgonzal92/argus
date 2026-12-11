namespace Atlas.DeviceService.Handlers;

public class UpdateUnitSettingsHandler : IRequestHandler<UpdateUnitSettingsCommand, UnitSettingsDto>
{
    public Task<UnitSettingsDto> Handle(UpdateUnitSettingsCommand command, CancellationToken ct) => Task.FromResult(new UnitSettingsDto());
}
