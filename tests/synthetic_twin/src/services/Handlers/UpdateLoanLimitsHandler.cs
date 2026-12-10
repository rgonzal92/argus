namespace Toolshed.Lending.Handlers;

public class UpdateLoanLimitsHandler : IRequestHandler<UpdateLoanLimitsCommand, LimitsDto>
{
    public Task<LimitsDto> Handle(UpdateLoanLimitsCommand command, CancellationToken ct) => Task.FromResult(new LimitsDto());
}
