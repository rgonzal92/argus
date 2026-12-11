namespace Atlas.DeviceService.Validators;

public class RunUnitDiagnosticsValidator : AbstractValidator<RunUnitDiagnosticsCommand>
{
    public RunUnitDiagnosticsValidator()
    {
        RuleFor(x => x.Depth).InclusiveBetween(1, 3);
        RuleFor(x => x.UnitId).NotEmpty().MaximumLength(64).Matches("^[A-Za-z0-9-]+$");
    }
}
