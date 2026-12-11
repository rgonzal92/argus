namespace Atlas.DeviceService.Handlers;

public class RunUnitDiagnosticsHandler : IRequestHandler<RunUnitDiagnosticsCommand, Unit>
{
    public Task<Unit> Handle(RunUnitDiagnosticsCommand command, CancellationToken ct) => Unit.Task;
}
