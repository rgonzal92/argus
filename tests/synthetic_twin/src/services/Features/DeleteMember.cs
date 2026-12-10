namespace Toolshed.Lending.Features;

public static class DeleteMember
{
    public record Command(string Id) : IRequest<bool>;

    public class Handler : IRequestHandler<Command, bool>
    {
        public Task<bool> Handle(Command command, CancellationToken ct) => Task.FromResult(true);
    }
}
