namespace Atlas.DeviceService.Features;

public static class GetZoneReportStats
{
    public record Query(string OrganizationId) : IRequest<ZoneReportStatsDto>;

    public class Validator : AbstractValidator<Query>
    {
        public Validator()
        {
            RuleFor(x => x.OrganizationId).NotEmpty();
        }
    }

    public class Handler : IRequestHandler<Query, ZoneReportStatsDto>
    {
        public Task<ZoneReportStatsDto> Handle(Query query, CancellationToken ct) => Task.FromResult(new ZoneReportStatsDto());
    }
}
