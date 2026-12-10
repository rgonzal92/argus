namespace Toolshed.Lending.Features;

public static class CancelReservation
{
    public record Command(string Id) : IRequest<bool>;

    public class Validator : AbstractValidator<Command>
    {
        public Validator()
        {
            RuleFor(x => x.Id).NotEmpty();
        }
    }

    public class Handler : IRequestHandler<Command, bool>
    {
        public Task<bool> Handle(Command command, CancellationToken ct) => Task.FromResult(true);
    }
}
