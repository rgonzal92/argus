namespace Atlas.DeviceService.Features;

public static class DeleteConfigTransfer
{
    public record Command(string Id) : IRequest<bool>;

    public class Handler : IRequestHandler<Command, bool>
    {
        public Task<bool> Handle(Command command, CancellationToken ct) => Task.FromResult(true);
    }
}
