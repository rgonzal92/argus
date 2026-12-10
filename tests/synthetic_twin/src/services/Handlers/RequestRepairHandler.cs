namespace Toolshed.Lending.Handlers;

public class RequestRepairHandler : IRequestHandler<RequestRepairCommand, Unit>
{
    public Task<Unit> Handle(RequestRepairCommand command, CancellationToken ct) => Unit.Task;
}
