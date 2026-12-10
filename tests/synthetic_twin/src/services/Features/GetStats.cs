namespace Toolshed.Lending.Features;

public static class GetStats
{
    public record Query(string Branch) : IRequest<StatsDto>;

    public class Validator : AbstractValidator<Query>
    {
        public Validator()
        {
            RuleFor(x => x.Branch).NotEmpty();
        }
    }

    public class Handler : IRequestHandler<Query, StatsDto>
    {
        public Task<StatsDto> Handle(Query query, CancellationToken ct) => Task.FromResult(new StatsDto());
    }
}
